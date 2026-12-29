#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["pillow"]
# ///
"""Agentic Vision 用の画像加工 CLI (Think -> Act -> Observe の Act 担当)。

エージェントがシェルで実行し、出力された PNG を画像として見る (Observe) ために使う。

座標のルール (重要):
  - 座標はすべて「元画像に対する 0.0〜1.0 の割合」(左上が 0,0)。
    crop や tile の出力にグリッドを重ねても、ラベルは元画像の座標で表示される。
    そのため、見えたラベルの値をそのまま次の crop に渡せる。
  - 例外は adjust の出力 (回転などで元画像と対応しなくなる)。
    adjust の出力を --source に指定したときだけ、座標はその画像自身の割合になる。

サブコマンド:
  init      作業フォルダを作り、EXIF の向きを反映した元画像を保存して基本情報を表示
  grid      座標グリッドを重ねる (全体または --box の範囲)
  crop      範囲を切り出して拡大 (常に元画像の画素から切り出すので画質が落ちない)
  upscale   小さい範囲をぼやけを抑えて拡大 (既定は簡易方式、--method edsr で AI 超解像)
  tile      N x M のタイルに分割 (境界の取りこぼしを防ぐため重なりあり)
  adjust    回転 / 反転 / コントラスト / 明るさ / シャープ / 二値化 など
  annotate  枠・点と番号を描く (数え上げや位置の検算用)
  list      これまでに作った画像の一覧

例:
  uv run vision.py init photo.jpg
  uv run vision.py grid --rows 8 --cols 8
  uv run vision.py crop 0.70 0.85 1.0 1.0
  uv run vision.py upscale --box 0.06,0.84,0.15,0.94
  uv run vision.py upscale --box 0.06,0.84,0.15,0.94 --method edsr
  uv run vision.py tile --rows 3 --cols 3
  uv run vision.py adjust --box 0.1,0.2,0.5,0.6 --rotate 90 --autocontrast --sharpen
  uv run vision.py annotate --points "0.12,0.30;0.18,0.33" --view 0,0.2,0.5,0.6
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

Image.MAX_IMAGE_PIXELS = 300_000_000

# 画像入力の上限 (長辺 px, 視覚トークン数)。28x28px で 1 トークン。超えた画像は縮小されてモデルに渡される。
# 出力をこの範囲に収めれば縮小されず、見えている画素座標を --px-of にそのまま使える。
# high は Claude 4.7 以降。standard はそれより前の Claude と、上限が分からないモデル。
TIERS = {"standard": (1568, 1568), "high": (2576, 4784)}
PATCH = 28
max_side, max_tokens = TIERS["standard"]  # init の --tier で決まり、manifest から読み込む
MIN_SIDE = 900          # 小さな切り出しはこの長辺まで拡大 (最大 MAX_UPSCALE 倍)
MAX_UPSCALE = 4.0
MAX_TILES_PER_SIDE = 16  # 誤指定で大量のファイルを作らないための上限 (16x16 = 256 枚)
EDSR_URL = "https://github.com/Saafke/EDSR_Tensorflow/raw/master/models/EDSR_x4.pb"
EDSR_MIN_BYTES = 30_000_000   # 約 38MB。ダウンロードが途中で切れたファイルを除外する
EDSR_MAX_PIXELS = 100_000     # これより大きい範囲は処理に時間がかかるため受け付けない (約 316x316px)

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "C:/Windows/Fonts/meiryo.ttc",
]


# ------------------------------------------------------------------ 共通
def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def font(size: int):
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def ws_dir(args) -> Path:
    return Path(args.ws or os.getenv("VISION_WS", "vision_ws")).resolve()


def set_tier(tier: str) -> None:
    global max_side, max_tokens
    max_side, max_tokens = TIERS[tier]


def fits(w: int, h: int) -> bool:
    cols, rows = -(-w // PATCH), -(-h // PATCH)
    return max(cols, rows) * PATCH <= max_side and cols * rows <= max_tokens


def max_scale(w: int, h: int) -> float:
    """縦横比を保ったまま上限に収まる最大の倍率。"""
    lo, hi = 0.0, max_side / max(w, h)
    for _ in range(40):
        mid = (lo + hi) / 2
        if fits(max(1, round(w * mid)), max(1, round(h * mid))):
            lo = mid
        else:
            hi = mid
    return lo


def load_manifest(ws: Path) -> dict:
    mf = ws / "manifest.json"
    if not mf.exists():
        die(f"{ws} が初期化されていません。先に `vision.py init <画像>` を実行してください。")
    m = json.loads(mf.read_text())
    set_tier(m.get("tier", "standard"))
    return m


def save_manifest(ws: Path, m: dict) -> None:
    (ws / "manifest.json").write_text(json.dumps(m, ensure_ascii=False, indent=1))


def parse_box(s: str | None) -> tuple[float, float, float, float] | None:
    if s is None:
        return None
    try:
        v = [float(x) for x in s.replace(" ", "").split(",")]
    except ValueError:
        die(f"box '{s}' は 'left,top,right,bottom' の形式で指定してください。")
    if len(v) != 4:
        die(f"box '{s}' は4つの数値が必要です。")
    return clamp_box(*v)


def clamp_box(l, t, r, b):
    c = lambda x: max(0.0, min(1.0, float(x)))  # noqa: E731
    l, r = sorted((c(l), c(r)))
    t, b = sorted((c(t), c(b)))
    return (l, t, r, b)


def px_box(img: Image.Image, box) -> tuple[int, int, int, int]:
    l, t, r, b = box
    return (round(l * img.width), round(t * img.height), round(r * img.width), round(b * img.height))


def require_size(img: Image.Image, box, what: str = "範囲") -> tuple[int, int, int, int]:
    """box の画素範囲を返す。幅か高さが 4px 未満なら終了する (幅ゼロでの 0 除算を防ぐ)。"""
    pb = px_box(img, box)
    if pb[2] - pb[0] < 4 or pb[3] - pb[1] < 4:
        die(f"{what}が小さすぎます (4px 未満): {fmt_box(box)}。範囲を広げてください。")
    return pb


def fit(img: Image.Image, upscale: bool = True) -> tuple[Image.Image, float]:
    """モデルに縮小されない大きさに収める。小さい切り出しは拡大する。倍率も返す。"""
    w, h = img.size
    if fits(w, h):
        s = max(1.0, min(MIN_SIDE / max(w, h), MAX_UPSCALE, max_scale(w, h))) if upscale else 1.0
    else:
        s = max_scale(w, h)
    if abs(s - 1.0) < 1e-3:
        return img, 1.0
    out = img.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
    return out, s


def next_name(m: dict, prefix: str) -> str:
    m.setdefault("counters", {})
    m["counters"][prefix] = m["counters"].get(prefix, 0) + 1
    return f"{prefix}_{m['counters'][prefix]}.png"


def open_original(ws: Path, m: dict) -> Image.Image:
    return Image.open(ws / m["original"]["file"]).convert("RGB")


def resolve_source(ws: Path, m: dict, source: str):
    """(画像, 元画像に対応しているか) を返す。対応している場合は常に元画像を返す。"""
    if source in ("original", m["original"]["file"]):
        return open_original(ws, m), True
    item = m["items"].get(source)
    if item is None:
        die(f"'{source}' が見つかりません。`vision.py list` で名前を確認してください。")
    if item.get("mappable"):
        # 切り出し・タイル・グリッドは元画像と対応しているので、元画像から処理し直す
        return open_original(ws, m), True
    return Image.open(ws / source).convert("RGB"), False


def emit(ws: Path, m: dict, name: str, img: Image.Image, meta: dict, scale: float) -> None:
    img.save(ws / name)
    meta = {**meta, "size": list(img.size)}
    m["items"][name] = meta
    save_manifest(ws, m)
    note = ""
    if scale < 0.9:
        note = " (縮小あり: 細部が必要ならもっと狭く切り出す)"
    elif scale > 1.001:
        note = " (拡大: 情報量は元画像の画素数が上限)"
    print(f"saved: {ws / name}")
    print(f"  size={img.size[0]}x{img.size[1]}  元画像1px → {scale:.2f}px{note}")
    if "box" in meta:
        print(f"  box(元画像座標)={fmt_box(meta['box'])}")


def px_to_global(m: dict, name: str, vals: list[float]) -> list[float]:
    """出力画像 name 上の画素座標 (x, y, x, y, ...) を元画像の割合座標に変換する。"""
    it = m["items"].get(name)
    if it is None or not it.get("mappable") or not it.get("box"):
        die(f"--px-of には元画像と対応する出力 (crop/tile/grid/overview) を指定してください: {name}")
    l, t, r, b = it["box"]
    w, h = it["size"]
    return [(l + v / w * (r - l)) if i % 2 == 0 else (t + v / h * (b - t)) for i, v in enumerate(vals)]


def fmt_box(b) -> str:
    return ",".join(f"{v:.3f}" for v in b)


def outlined(d: ImageDraw.ImageDraw, xy, text, fnt, fill=(255, 255, 0)):
    # 古い Pillow の load_default() はビットマップフォントで .size を持たない
    size = getattr(fnt, "size", 11)
    d.text(xy, text, fill=fill, font=fnt, stroke_width=max(2, size // 8), stroke_fill=(0, 0, 0))


def nice_step(span: float, n: int) -> float:
    """span を約 n 分割する「きりのいい」刻み幅。"""
    raw = span / max(1, n)
    for s in (0.001, 0.002, 0.0025, 0.005, 0.01, 0.02, 0.025, 0.05, 0.1, 0.125, 0.2, 0.25, 0.5, 1.0):
        if s >= raw * 0.999:
            return s
    return 1.0


def label_fmt(step: float) -> str:
    """刻み幅を正確に表せる桁数の書式 (0.125 → 3 桁、0.0025 → 4 桁)。"""
    d = next((d for d in range(2, 6) if abs(round(step, d) - step) < 1e-9), 6)
    return f"{{:.{d}f}}"


# ------------------------------------------------------------------ コマンド
def load_image(path: str) -> tuple[Image.Image, int | None, list[str]]:
    """画像を RGB で読む。(画像, EXIF の向き, 注意書き) を返す。
    透過画像は白背景に合成する (そのまま RGB にすると透明部分が黒くなるため)。
    アニメーションは最初のフレームだけを使う。HEIC/HEIF は pillow-heif があれば読める。"""
    notes: list[str] = []
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    try:
        src = Image.open(path)
    except Exception as e:  # noqa: BLE001
        hint = ""
        if Path(path).suffix.lower() in (".heic", ".heif"):
            hint = " HEIC/HEIF は pillow-heif を追加で入れると開ける (uv なら `uv run --with pillow-heif ...`)。"
        elif Path(path).suffix.lower() in (".pdf", ".svg"):
            hint = " PDF/SVG は非対応。PNG などに書き出してから渡す。"
        die(f"画像を開けません: {path} ({e}).{hint}")
    exif_orient = None
    try:
        exif_orient = src.getexif().get(0x0112)
    except Exception:  # noqa: BLE001
        pass
    if getattr(src, "n_frames", 1) > 1:
        notes.append(f"{src.n_frames} フレームのアニメーションなので最初のフレームだけを使う。")
    img = ImageOps.exif_transpose(src)
    if img.mode.startswith("I") or img.mode == "F":
        # 16bit/32bit/浮動小数の画像は convert("RGB") だと 255 超が切り詰められて真っ白になる
        img = img.convert("F") if img.mode == "F" else img.convert("I")
        lo, hi = img.getextrema()
        if img.mode == "F" and 0 <= lo and hi <= 1.0:
            lo, hi = 0.0, 1.0  # 0〜1 の浮動小数画像は絶対値のまま 0〜255 にする
        if lo < 0 or hi > 255 or img.mode == "F":
            k = 255.0 / (hi - lo) if hi > lo else 0.0
            img = img.point(lambda p: (p - lo) * k)
            notes.append(f"{src.mode} の画像を 8bit に変換した (値 {lo:g}〜{hi:g} を 0〜255 に伸長)。")
        img = img.convert("L")
    if "A" in img.getbands() or "transparency" in img.info:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, rgba)
        notes.append("透過部分は白背景に合成した。")
    return img.convert("RGB"), exif_orient, notes


def cmd_init(args):
    set_tier(args.tier)
    ws = ws_dir(args)
    ws.mkdir(parents=True, exist_ok=True)
    img, exif_orient, notes = load_image(args.image)
    img.save(ws / "original.png")
    m = {"original": {"file": "original.png", "source": str(Path(args.image).resolve()), "size": list(img.size)},
         "tier": args.tier, "items": {}, "counters": {}}
    overview, s = fit(img, upscale=False)
    overview.save(ws / "overview.png")
    m["items"]["overview.png"] = {"kind": "overview", "box": [0, 0, 1, 1], "mappable": True, "size": list(overview.size)}
    save_manifest(ws, m)
    w, h = img.size
    print(f"workspace: {ws}")
    print(f"original : {w}x{h} ({w * h / 1e6:.1f}MP)  EXIF orientation={exif_orient or 'なし'}"
          f"{' → 補正済み' if exif_orient and exif_orient != 1 else ''}")
    print(f"overview : {ws / 'overview.png'}  (元画像1px → {s:.2f}px)")
    for note in notes:
        print(f"  注意: {note}")
    if 0.75 <= s < 0.999:
        print("  全体表示はほぼ等倍。小さい文字や細い線は crop で拡大すると読みやすくなる。")
    elif s < 0.75:
        print(f"  全体表示は約 1/{1 / s:.1f} に縮小されている。"
              f"元画像の {1 / s:.1f}px 未満の細部 (小さい文字・細い線) は全体表示では見えていない前提で扱う。")
        k = max(1, round(1 / s))
        print(f"  目安: 等倍で見るには一辺が全体の 1/{k} 程度の範囲を crop する。")
    else:
        print("  全体表示でも画素は失われていない。細部は crop で拡大すると読みやすくなる。")


def cmd_grid(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img, mappable = resolve_source(ws, m, args.source)
    box = parse_box(args.box) or (tuple(m["items"][args.source]["box"])
                                 if mappable and args.source in m["items"] else (0, 0, 1, 1))
    view = img.crop(require_size(img, box))
    view, s = fit(view)
    w, h = view.size
    l, t, r, b = box
    ov = Image.new("RGBA", view.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    fs = max(14, min(28, w // 45))
    fnt = font(fs)
    lw = max(1, w // 700)

    def lines(lo, hi, n):
        st = nice_step(hi - lo, n)
        k0 = int(lo / st + 0.999)
        vals = []
        k = k0
        while k * st <= hi + 1e-9:
            vals.append(round(k * st, 6))
            k += 1
        return vals, st

    xs, sx = lines(l, r, args.cols)
    ys, sy = lines(t, b, args.rows)
    fx, fy = label_fmt(sx), label_fmt(sy)
    for v in xs:
        x = min(w - 1, round((v - l) / (r - l) * w))
        d.line([(x, 0), (x, h)], fill=(255, 0, 0, 160), width=lw)
        lab = fx.format(v)
        tx = min(max(2, x + 3), w - d.textlength(lab, font=fnt) - 3)
        outlined(d, (tx, 2), lab, fnt)
    for v in ys:
        y = min(h - 1, round((v - t) / (b - t) * h))
        d.line([(0, y), (w, y)], fill=(255, 0, 0, 160), width=lw)
        ty = min(max(2, y + 2), h - fs - 6)
        outlined(d, (2, ty), fy.format(v), fnt, fill=(0, 255, 255))
    out = Image.alpha_composite(view.convert("RGBA"), ov).convert("RGB")
    name = next_name(m, "grid")
    meta = {"kind": "grid", "box": list(box) if mappable else None, "mappable": mappable, "parent": args.source}
    if not mappable:
        meta.pop("box")
    emit(ws, m, name, out, meta, s)
    if mappable:
        print("  ラベルは元画像座標 (黄=x, 水色=y)。そのまま crop に渡せる。")
    else:
        print(f"  ラベルは {args.source} 自身の座標。crop するときは --source {args.source} を付ける。")


def cmd_crop(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img, mappable = resolve_source(ws, m, args.source)
    vals = [args.left, args.top, args.right, args.bottom]
    if args.px_of:
        if not mappable:
            die(f"--px-of は元画像座標を返すので、元画像と対応しない --source {args.source} とは併用できません。")
        vals = px_to_global(m, args.px_of, vals)
    box = clamp_box(*vals)
    pb = require_size(img, box, "切り出し範囲")
    if args.pad:
        pw, ph = (pb[2] - pb[0]) * args.pad, (pb[3] - pb[1]) * args.pad
        box = clamp_box(box[0] - pw / img.width, box[1] - ph / img.height,
                        box[2] + pw / img.width, box[3] + ph / img.height)
        pb = px_box(img, box)
    out, s = fit(img.crop(pb))
    name = next_name(m, "crop")
    meta = {"kind": "crop", "mappable": mappable, "parent": args.source}
    if mappable:
        meta["box"] = list(box)
    else:
        meta["local_box"] = list(box)
    emit(ws, m, name, out, meta, s)
    print(f"  元画像の画素範囲: {pb[2] - pb[0]}x{pb[3] - pb[1]}px")


def simple_upscale(img: Image.Image, scale: int) -> Image.Image:
    """ごく弱くぼかしてから、2 倍ずつ Lanczos 拡大して弱くシャープにする。
    ぼかしは拡大時にドット状のギザつきが強調されるのを和らげる程度で、ノイズ除去ではない
    (JPEG のブロックノイズは消えない)。強いフィルタはノイズを強調して逆効果だったので控えめにしている。"""
    img = img.filter(ImageFilter.GaussianBlur(0.4))
    while scale > 1:
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
        img = img.filter(ImageFilter.UnsharpMask(radius=1.5, percent=40, threshold=3))
        scale //= 2
    return ImageEnhance.Contrast(img).enhance(1.08)


def edsr_model_path() -> Path:
    cache = Path(os.environ.get("VISION_MODEL_DIR", Path.home() / ".cache" / "agentic-vision"))
    path = cache / "EDSR_x4.pb"
    if path.exists() and path.stat().st_size >= EDSR_MIN_BYTES:
        return path
    cache.mkdir(parents=True, exist_ok=True)
    print(f"EDSR の重み (約38MB) を取得します: {EDSR_URL}", file=sys.stderr)
    tmp = path.with_suffix(".part")
    try:
        urllib.request.urlretrieve(EDSR_URL, tmp)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        die(f"EDSR の重みを取得できませんでした ({e})。ネットワークを確認するか、"
            f"EDSR_x4.pb を {cache} に置いてください。簡易方式 (--method simple) は使えます。")
    if tmp.stat().st_size < EDSR_MIN_BYTES:
        tmp.unlink(missing_ok=True)
        die("取得した EDSR の重みのサイズが想定より小さいため破棄しました。再実行してください。")
    tmp.replace(path)
    return path


def edsr_upscale(img: Image.Image) -> Image.Image:
    try:
        import cv2
        import numpy as np
        sr = cv2.dnn_superres.DnnSuperResImpl_create()
    except (ImportError, AttributeError):
        die("EDSR には opencv-contrib-python が必要です (uv なら `uv run --with opencv-contrib-python ...`、それ以外は環境に合った方法で追加)。"
            "入れられない場合は --method simple を使ってください。")
    sr.readModel(str(edsr_model_path()))
    sr.setModel("edsr", 4)
    bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    return Image.fromarray(cv2.cvtColor(sr.upsample(bgr), cv2.COLOR_BGR2RGB))


def cmd_upscale(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img = open_original(ws, m)
    box = clamp_box(*(parse_box(args.box) or die("--box l,t,r,b を指定してください。")))
    pb = require_size(img, box)
    w, h = pb[2] - pb[0], pb[3] - pb[1]
    crop = img.crop(pb)
    if args.method == "edsr":
        if w * h > EDSR_MAX_PIXELS:
            die(f"範囲が大きすぎます ({w}x{h}px)。EDSR は遅いので約 316x316px 以下に絞ってください。")
        out = edsr_upscale(crop)
    else:
        # 拡大後に fit で縮められる大きさまで拡大しても無駄で、大きな範囲ではメモリも使い切る
        scale = args.scale
        while scale > 1 and not fits(w * scale, h * scale):
            scale //= 2
        if scale < 2:
            die(f"範囲が大きすぎます ({w}x{h}px)。upscale は小さい範囲向けなので、crop を使うか範囲を絞ってください。")
        if scale != args.scale:
            print(f"  出力が大きくなりすぎるので倍率を {args.scale} → {scale} に下げた。")
        out = simple_upscale(crop, scale)
    out, _ = fit(out, upscale=False)
    name = next_name(m, "upscale")
    meta = {"kind": "upscale", "mappable": True, "parent": "original", "box": list(box), "method": args.method}
    emit(ws, m, name, out, meta, out.width / w)
    print(f"  元画像の画素範囲: {w}x{h}px  方式: {args.method}")
    print("  注意: 補間・超解像は元画像にない細部を作らない (EDSR は推定で描き足す)。"
          "位置や形の確認に使い、文字の読み取りの根拠にはしない。")


def cmd_tile(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img = open_original(ws, m)
    l, t, r, b = parse_box(args.box) or (0, 0, 1, 1)
    rows, cols = (max(1, min(n, MAX_TILES_PER_SIDE)) for n in (args.rows, args.cols))
    if (rows, cols) != (args.rows, args.cols):
        print(f"  警告: 分割数を {args.rows}x{args.cols} → {rows}x{cols} に制限した (1〜{MAX_TILES_PER_SIDE})。"
              "1 タイルあたりの対象が想定より多くなるので、--box で範囲を分けて tile し直す。", file=sys.stderr)
    ov = max(0.0, min(args.overlap, 0.5))
    cw, ch = (r - l) / cols, (b - t) / rows
    require_size(img, (l, t, l + cw, t + ch), "1 タイルあたりの範囲")
    print(f"tiles ({rows}x{cols}, overlap={ov:.0%})")
    if ov > 0 and not args.no_frame:
        print("  各タイルの水色の枠が担当範囲。数えるときは「中心が枠の内側にある対象」だけ数えれば、"
              "重なり部分の二重カウントが起きない。")
    for i in range(rows):
        for j in range(cols):
            core = (l + j * cw, t + i * ch, l + (j + 1) * cw, t + (i + 1) * ch)
            box = clamp_box(l + (j - ov) * cw, t + (i - ov) * ch, l + (j + 1 + ov) * cw, t + (i + 1 + ov) * ch)
            box = (max(box[0], l), max(box[1], t), min(box[2], r), min(box[3], b))
            out, s = fit(img.crop(px_box(img, box)))
            if ov > 0 and not args.no_frame:
                d = ImageDraw.Draw(out)
                bw, bh = box[2] - box[0], box[3] - box[1]
                fx = lambda v: (v - box[0]) / bw * out.width  # noqa: E731
                fy = lambda v: (v - box[1]) / bh * out.height  # noqa: E731
                d.rectangle((fx(core[0]), fy(core[1]), fx(core[2]) - 1, fy(core[3]) - 1),
                            outline=(0, 220, 255), width=max(2, out.width // 500))
            name = next_name(m, "tile")
            out.save(ws / name)
            m["items"][name] = {"kind": "tile", "row": i, "col": j, "box": list(box), "mappable": True,
                                "size": list(out.size)}
            print(f"  {ws / name}  [r{i} c{j}] box={fmt_box(box)}  ×{s:.2f}")
    save_manifest(ws, m)


def cmd_adjust(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img, mappable = resolve_source(ws, m, args.source)
    box = parse_box(args.box)
    if box is None and mappable and args.source in m["items"]:
        box = tuple(m["items"][args.source]["box"])
    if box:
        img = img.crop(require_size(img, box))
    # 拡大は加工前に行う (二値化・シャープ化は拡大後の方が効果が高い)
    img, s = fit(img)
    ops = []
    if args.gray:
        img = ImageOps.grayscale(img).convert("RGB"); ops.append("gray")
    if args.autocontrast:
        img = ImageOps.autocontrast(img, cutoff=1); ops.append("autocontrast")
    if args.equalize:
        img = ImageOps.equalize(img); ops.append("equalize")
    if args.contrast != 1.0:
        img = ImageEnhance.Contrast(img).enhance(max(0.1, min(args.contrast, 5.0))); ops.append(f"contrast={args.contrast}")
    if args.brightness != 1.0:
        img = ImageEnhance.Brightness(img).enhance(max(0.1, min(args.brightness, 5.0))); ops.append(f"brightness={args.brightness}")
    if args.sharpen:
        img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=160, threshold=2)); ops.append("sharpen")
    if args.invert:
        img = ImageOps.invert(img); ops.append("invert")
    if args.threshold is not None:
        g = ImageOps.grayscale(img)
        th = args.threshold
        img = g.point(lambda p: 255 if p > th else 0).convert("RGB"); ops.append(f"threshold={th}")
    if args.rotate % 360:
        img = img.rotate(-args.rotate, expand=True, resample=Image.BICUBIC, fillcolor=(255, 255, 255))
        ops.append(f"rotate={args.rotate}")
    if args.flip == "horizontal":
        img = ImageOps.mirror(img); ops.append("flip=h")
    elif args.flip == "vertical":
        img = ImageOps.flip(img); ops.append("flip=v")
    if not ops:
        die("加工内容が指定されていません (--rotate / --autocontrast / --sharpen など)。")
    img, s2 = fit(img, upscale=False)
    name = next_name(m, "adjust")
    meta = {"kind": "adjust", "mappable": False, "parent": args.source, "ops": ops}
    if box:
        meta["from_box"] = list(box)
    emit(ws, m, name, img, meta, s * s2)
    print(f"  ops: {', '.join(ops)}")
    print(f"  この画像は元画像座標と対応しない。ここから切り出すときは --source {name} を付ける (座標はこの画像の割合)。")


def parse_list(s: str | None, n: int, what: str):
    if not s:
        return []
    out = []
    for chunk in s.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            v = [float(x) for x in chunk.split(",")]
        except ValueError:
            die(f"{what} '{chunk}' の数値が読めません。")
        if len(v) != n:
            die(f"{what} '{chunk}' は {n} 個の数値が必要です。")
        out.append(v)
    return out


def cmd_annotate(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    img, mappable = resolve_source(ws, m, args.source)
    boxes = parse_list(args.boxes, 4, "box")
    points = parse_list(args.points, 2, "point")
    if args.px_of:
        if not mappable:
            die(f"--px-of は元画像座標を返すので、元画像と対応しない --source {args.source} とは併用できません。")
        boxes = [px_to_global(m, args.px_of, bx) for bx in boxes]
        points = [px_to_global(m, args.px_of, pt) for pt in points]
    if not boxes and not points:
        die("--boxes か --points を指定してください。")
    labels = [x.strip() for x in args.labels.split(";")] if args.labels else []
    # --px-of の既定の表示範囲は丸めずに使う (文字列経由で丸めると印が数 px ずれる)
    view = parse_box(args.view) or (tuple(m["items"][args.px_of]["box"]) if args.px_of else (0, 0, 1, 1))
    vl, vt, vr, vb = view
    base = img.crop(require_size(img, view, "--view の範囲"))
    base, s = fit(base)
    w, h = base.size
    d = ImageDraw.Draw(base, "RGBA")
    fs = max(14, min(26, w // 50))
    fnt = font(fs)
    lw = max(2, w // 450)

    def to_px(x, y):
        return ((x - vl) / (vr - vl) * w, (y - vt) / (vb - vt) * h)

    k = 0
    for bx in boxes:
        lab = labels[k] if k < len(labels) else str(k + 1)
        k += 1
        l, t, r, b = clamp_box(*bx)
        x0, y0 = to_px(l, t)
        x1, y1 = to_px(r, b)
        d.rectangle((x0, y0, x1, y1), outline=(255, 0, 0, 255), width=lw)
        tw = d.textlength(lab, font=fnt)
        d.rectangle((x0, y0 - fs - 6 if y0 > fs + 6 else y0, x0 + tw + 8, (y0 if y0 > fs + 6 else y0 + fs + 6)),
                    fill=(255, 0, 0, 220))
        d.text((x0 + 4, (y0 - fs - 5) if y0 > fs + 6 else y0 + 1), lab, fill=(255, 255, 255), font=fnt)
    rad = max(5, w // 160)
    for p in points:
        lab = labels[k] if k < len(labels) else str(k + 1)
        k += 1
        x, y = to_px(*p)
        d.ellipse((x - rad, y - rad, x + rad, y + rad), outline=(255, 0, 255, 255), width=lw)
        outlined(d, (x + rad + 2, y - fs // 2), lab, fnt, fill=(255, 0, 255))
    name = next_name(m, "annot")
    meta = {"kind": "annotate", "mappable": False, "parent": args.source, "view": list(view),
            "n_boxes": len(boxes), "n_points": len(points)}
    emit(ws, m, name, base, meta, s)
    print(f"  描画: 枠 {len(boxes)} 個 + 点 {len(points)} 個 = 計 {k} 個。"
          "印のない対象・二重の印・ずれた印がないか確認すること。")
    if points:
        where = "元画像" if mappable else f"{args.source} 自身"
        coords = "; ".join(f"{labels[len(boxes) + i] if len(boxes) + i < len(labels) else len(boxes) + i + 1}="
                           f"({x:.3f},{y:.3f})" for i, (x, y) in enumerate(points))
        print(f"  点の座標 ({where}の割合): {coords}")


def cmd_list(args):
    ws = ws_dir(args)
    m = load_manifest(ws)
    o = m["original"]
    print(f"original.png  {o['size'][0]}x{o['size'][1]}  ← {o['source']}")
    for name, it in m["items"].items():
        extra = f"box={fmt_box(it['box'])}" if it.get("box") else \
            ("ops=" + ",".join(it.get("ops", [])) if it.get("ops") else "")
        print(f"{name:14s} {it['kind']:9s} {'map' if it.get('mappable') else '---'}  {extra}")


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ws", help="作業フォルダ (既定: ./vision_ws または環境変数 VISION_WS)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="作業フォルダを初期化")
    p.add_argument("image")
    p.add_argument("--tier", choices=list(TIERS), default="standard",
                   help="出力画像の大きさの上限。high: Claude 4.7 以降 (長辺 2576px / 4784 トークン)。"
                        "standard: それ以外と、上限が分からないモデル (長辺 1568px / 1568 トークン、既定)")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("grid", help="座標グリッドを重ねる")
    p.add_argument("--source", default="original")
    p.add_argument("--box", help="この範囲だけ表示 (元画像座標 l,t,r,b)")
    p.add_argument("--rows", type=int, default=6)
    p.add_argument("--cols", type=int, default=6)
    p.set_defaults(func=cmd_grid)

    p = sub.add_parser("crop", help="切り出して拡大")
    for k in ("left", "top", "right", "bottom"):
        p.add_argument(k, type=float)
    p.add_argument("--source", default="original", help="adjust の出力から切り出すときだけ指定")
    p.add_argument("--pad", type=float, default=0.0, help="範囲を各辺この割合だけ広げる (例 0.1)")
    p.add_argument("--px-of", help="座標を、この出力画像 (crop_1.png など) 上の画素位置として解釈する")
    p.set_defaults(func=cmd_crop)

    p = sub.add_parser("upscale", help="小さい範囲をぼやけを抑えて拡大")
    p.add_argument("--box", required=True, help="拡大する範囲 (元画像座標 l,t,r,b)")
    p.add_argument("--method", choices=["simple", "edsr"], default="simple",
                   help="simple: 簡易方式 (既定)。edsr: AI 超解像 4 倍 (opencv-contrib-python が必要、初回に重みを取得)")
    p.add_argument("--scale", type=int, choices=[2, 4], default=4, help="simple の倍率 (edsr は 4 倍固定)")
    p.set_defaults(func=cmd_upscale)

    p = sub.add_parser("tile", help="タイル分割")
    p.add_argument("--rows", type=int, default=2, help=f"行数 (1〜{MAX_TILES_PER_SIDE}。超えると上限に切り詰めて警告)")
    p.add_argument("--cols", type=int, default=2, help=f"列数 (1〜{MAX_TILES_PER_SIDE}。超えると上限に切り詰めて警告)")
    p.add_argument("--overlap", type=float, default=0.1)
    p.add_argument("--box", help="この範囲だけをタイル分割 (元画像座標)")
    p.add_argument("--no-frame", action="store_true", help="担当範囲の水色枠を描かない (文字読み取り時など)")
    p.set_defaults(func=cmd_tile)

    p = sub.add_parser("adjust", help="向き・見やすさの調整")
    p.add_argument("--source", default="original")
    p.add_argument("--box", help="この範囲だけ切り出して加工 (元画像座標)")
    p.add_argument("--rotate", type=float, default=0.0, help="時計回りの角度 (90, 180, -12 など)")
    p.add_argument("--flip", choices=["none", "horizontal", "vertical"], default="none")
    p.add_argument("--contrast", type=float, default=1.0)
    p.add_argument("--brightness", type=float, default=1.0)
    p.add_argument("--autocontrast", action="store_true")
    p.add_argument("--equalize", action="store_true", help="ヒストグラム平坦化 (暗い部分を見やすくする)")
    p.add_argument("--sharpen", action="store_true")
    p.add_argument("--gray", action="store_true")
    p.add_argument("--invert", action="store_true")
    p.add_argument("--threshold", type=int, help="0-255 で二値化 (かすれた文字に)")
    p.set_defaults(func=cmd_adjust)

    p = sub.add_parser("annotate", help="枠・点と番号を描く")
    p.add_argument("--source", default="original")
    p.add_argument("--boxes", help='"l,t,r,b;l,t,r,b" (元画像座標)')
    p.add_argument("--points", help='"x,y;x,y" (元画像座標)')
    p.add_argument("--labels", help='"A;B;C" (省略時は 1,2,3...)')
    p.add_argument("--view", help="この範囲だけ表示 (元画像座標 l,t,r,b)")
    p.add_argument("--px-of", help="座標を、この出力画像 (tile_1.png など) 上の画素位置として解釈する。"
                   "--view 省略時はその画像と同じ範囲を表示")
    p.set_defaults(func=cmd_annotate)

    p = sub.add_parser("list", help="作った画像の一覧")
    p.set_defaults(func=cmd_list)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
