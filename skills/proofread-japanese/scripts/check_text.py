#!/usr/bin/env python3
"""日本語の文章を機械的に点検する。標準ライブラリだけで動く。

scan     誤りや読みにくさの候補を行番号付きで出す
compare  原文と直した文章を比べ、意味に関わる語句の増減を出す

どちらの出力も候補であり、直すかどうかは文脈を読んで決める。

使い方:
  uv run --no-project check_text.py scan 文書.md [--max-length 80] [--max-ten 3] [--json]
  uv run --no-project check_text.py compare 原文.md 直した文章.md [--json]

ファイル名に - を指定すると標準入力から読む。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

# ---------------------------------------------------------------- 前処理

FENCE = re.compile(r"^\s*(```+|~~~+)")
INLINE_CODE = re.compile(r"`+[^`\n]+`+")
URL = re.compile(r"https?://[^\s<>()（）「」、。]+")
LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
HTML_TAG = re.compile(r"</?[A-Za-z][^>\n]*>")
SENTENCE = re.compile(r"[^。！？!?]*[。！？!?]+[」』）)]*|[^。！？!?]+$")


def read_text(name: str) -> str:
    if name == "-":
        return sys.stdin.read()
    return Path(name).read_text(encoding="utf-8")


def body_lines(text: str) -> list[tuple[int, str]]:
    """フロントマターとコードブロックを除いた (行番号, 行) を返す。"""
    lines = text.splitlines()
    result: list[tuple[int, str]] = []
    start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    fence: str | None = None
    for number, line in enumerate(lines[start:], start + 1):
        match = FENCE.match(line)
        if match:
            mark = match.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
            continue
        if fence is None:
            result.append((number, line))
    return result


def plain(line: str) -> str:
    """コード、URL、リンク先、タグを取り除く。コードは名詞1つとして残す。"""
    line = INLINE_CODE.sub("〓", line)
    line = LINK.sub(r"\1", line)
    line = URL.sub("〓", line)
    return HTML_TAG.sub("", line)


def is_heading(line: str) -> bool:
    return line.lstrip().startswith("#")


def is_table(line: str) -> bool:
    return line.lstrip().startswith("|")


def is_list(line: str) -> bool:
    return bool(re.match(r"\s*([-*+]|\d+[.)])\s", line))


def strip_marks(line: str) -> str:
    line = re.sub(r"^\s*(?:>\s*)*", "", line)
    line = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line)
    return line.replace("**", "").strip()


def sentences(line: str) -> list[str]:
    return [s.strip() for s in SENTENCE.findall(line) if s.strip()]


# ---------------------------------------------------------------- scan

PATTERNS: list[tuple[str, str, str]] = [
    # (分類, 正規表現, 説明)
    ("冗長", r"する?ことが(?:できる|できます|できない|できません|可能)", "「〜できる」と書けないか"),
    ("冗長", r"の?(?:確認|変更|設定|修正|検討|調査|対応|実施|作成|削除|追加|更新|導入|分析|評価|検証|説明|報告)を(?:行[うっいわえ]|実施[しす])", "「〜する」と書けないか"),
    ("冗長", r"まず最初|一番最[初後]|後で後悔|いまだ未|いまだに未|約[0-9０-９一二三四五六七八九十百千万]+[^、。]{0,3}ほど|各[^、。\s]{1,6}ごと|過半数を超え|返事を返|従来から|必ず必要", "意味が重なっていないか"),
    ("冗長", r"という(?:形|ふう|風)[にでの]", "削れないか"),
    ("翻訳調", r"を可能に(?:し|す)|をもたら|によって[^、。]{1,20}され", "何がどうなるかを述べる文にできないか"),
    ("翻訳調", r"最も[^、。]{1,20}(?:の一つ|の1つ|のひとつ)", "「特に〜」と書けないか"),
    ("翻訳調", r"あなた(?:の|は|が|に|を)", "代名詞なしで書けないか"),
    ("翻訳調", r"(?:いくつか|多く|すべて|ほとんど)の[^、。]{1,12}[はが]、", "数量を述語で書けないか"),
    ("曖昧", r"のように[^、。]{1,20}(?:ない|なかった|ません)", "否定の範囲が二通りに読めないか"),
    ("曖昧", r"(?:すべて|全て|全部|みんな|全員)[^、。]{0,15}(?:ない|ません|なかった)", "全部の否定か一部の否定か"),
    ("曖昧", r"適切[にな]|適宜|必要に応じて|なるべく|できるだけ早", "判断の基準や期限が書けないか"),
    ("二重否定", r"ない(?:わけ|こと)(?:では|でも|は|も)(?:ない|ありません)|なく(?:は|も)(?:ない|ありません)|ないとは(?:言|い|限)", "肯定で書けないか。断定を避ける意図なら残す"),
    ("敬語", r"お[^、。\s]{1,6}になられ|おっしゃられ|ご覧になられ|お越しになられ", "二重敬語ではないか"),
    ("敬語", r"[まかたわらがなば]させていただ", "「さ」が余分ではないか"),
    ("敬語", r"ご[^、。\s]{1,4}され(?:る|た|ます|ました|て)", "「ご〜になる」か「〜される」ではないか"),
    ("敬語", r"ご?拝見(?:いただ|くださ|して(?:いただ|くださ))|(?:弊社|当社|私ども)の[^、。]{1,12}(?:おっしゃ|いらっしゃ)|伺ってください|(?:お客様|先生)[がは]申", "相手の動作に謙譲語、自社の人に尊敬語を使っていないか"),
    ("敬語", r"させていただ", "許可や恩恵がある場面か"),
    ("文法", r"(?:見|食べ|出|決め|覚え|考え|受け|続け|信じ|起き|着|寝|調べ|答え|変え|来|集め|伝え)れ(?:る|た|て|ない|ま[すせし])", "ら抜き言葉ではないか"),
    ("誤字", r"尊守|粉失|気ず[いかきくけこ]|[基近片]ず[いかきくけこ]|現状(?:に復|回復)|こんにちわ|こんばんわ|シュミレ|コミニュ|的を得|怒り心頭に達", "誤字や言い方の誤りではないか"),
    ("文法", r"違[くか](?:て|った|ない)|ちがくて", "「違って」「違った」ではないか"),
    ("文法", r"(?:のの|をを|がが|にに|はは|でで|とと)(?![ぁ-ん]?も)", "同じ文字が重なっていないか"),
    ("文法", r"を[^、。]{1,8}を(?:する|した|し|行)", "「を」が重なっていないか"),
    ("誇張", r"革新的|画期的|圧倒的|劇的に|究極の|シームレス|包括的|魔法のよう|ゲームチェンジャー", "事実や数値で述べられないか"),
    ("定型文", r"いかがでした|結論から言うと|言うまでもなく|今後の動向に|と言っても過言では|鍵となります|重要な役割を果たし", "削っても情報が減らないか"),
    ("記号", r"[—―]", "読点、括弧、文の分割にできないか"),
    ("記号", r"[ｦ-ﾟ]", "半角カタカナではないか"),
    ("記号", r"[Ａ-Ｚａ-ｚ０-９]", "全角の英数字ではないか"),
    ("記号", r"[ぁ-んァ-ヶ一-龠][,.;](?:[ぁ-んァ-ヶ一-龠]|$)", "日本語の句読点が半角になっていないか"),
    ("記号", r"(?:です|ます|した|せん|る)[:：]\s*$", "文をコロンで次につないでいないか"),
]
COMPILED = [(kind, re.compile(pattern), note) for kind, pattern, note in PATTERNS]
BOLD = re.compile(r"\*\*(.+?)\*\*")
NO_COUNT = re.compile(r"[^、。のもそこあど\s]{1,8}の[^、。の]{1,6}の[^、。の]{1,6}の[^、。の]")

VARIANTS: list[tuple[str, ...]] = [
    ("及び", "および"), ("又は", "または"), ("並びに", "ならびに"), ("若しくは", "もしくは"),
    ("既に", "すでに"), ("全て", "すべて"), ("様々", "さまざま"), ("予め", "あらかじめ"),
    ("出来る", "できる"), ("出来ます", "できます"), ("出来ない", "できない"),
    ("下さい", "ください"), ("頂き", "いただき"), ("致し", "いたし"),
    ("子供", "子ども"), ("分かり", "わかり"), ("分かる", "わかる"),
    ("但し", "ただし"), ("更に", "さらに"), ("但し書き", "ただし書き"),
    ("事が", "ことが"), ("行なう", "行う"), ("行なっ", "行っ"),
    ("申込み", "申し込み"), ("問合せ", "問い合わせ"), ("取扱い", "取り扱い"), ("見積り", "見積もり"),
    ("インターフェース", "インターフェイス"), ("ウェブ", "Web"),
    ("取消す", "取り消す"), ("取消し", "取り消し"),
    ("か月", "ヶ月", "ヵ月", "カ月", "ケ月"), ("か所", "ヶ所", "ヵ所", "カ所", "箇所"),
]

POLITE_END = re.compile(r"(?:です|ます|でした|ました|ません|ください|でしょう|ましょう)(?:か|ね|よ)?[。！？!?」』）)]*$")
PLAIN_END = re.compile(r"(?:である|だ|だった|であった|だろう|であろう|[うくすつぬむるぐぶ]|[いなし]い|[たっ]た|ない)[。][」』）)]*$")
CONJUNCTION = re.compile(r"^(しかし|また|さらに|そのため|このため|一方|ただし|つまり|そして|なお|次に)[、\s]?")
KATAKANA = re.compile(r"[ァ-ヴー]{3,}")


def scan(text: str, max_length: int, max_ten: int) -> list[dict]:
    found: list[dict] = []

    def add(line: int, kind: str, excerpt: str, note: str) -> None:
        found.append({"line": line, "kind": kind, "text": excerpt.strip()[:60], "note": note})

    counts: Counter[str] = Counter()
    where: dict[str, list[int]] = defaultdict(list)
    polite: list[int] = []
    plain_form: list[int] = []
    previous_conjunction: tuple[str, int] | None = None
    ends: list[tuple[str, int]] = []
    spaced: list[int] = []
    in_list = False
    list_items: list[tuple[int, bool]] = []
    unspaced: list[int] = []

    for number, raw in [*body_lines(text), (0, "# 終わり")]:
        line = plain(raw)
        if not line.strip():
            continue

        for kind, pattern, note in COMPILED:
            for match in pattern.finditer(line):
                begin = max(0, match.start() - 8)
                add(number, kind, line[begin : match.end() + 8], note)

        for match in BOLD.finditer(line):
            inner = match.group(1)
            if inner[0] in "「『（(\"'" or inner[-1] in "」』）)。、：:":
                add(number, "記号", match.group(), "太字の内側の端に括弧や句読点がないか")

        for match in KATAKANA.finditer(line):
            counts[match.group()] += 1
            where[match.group()].append(number)
        for group in VARIANTS:
            for form in group:
                hits = line.count(form)
                if hits:
                    counts[form] += hits
                    where[form].extend([number] * hits)
        if re.search(r"[ぁ-んァ-ヶ一-龠] [A-Za-z0-9]|[A-Za-z0-9] [ぁ-んァ-ヶ一-龠]", strip_marks(line)):
            spaced.append(number)
        if re.search(r"[ぁ-んァ-ヶ一-龠][A-Za-z0-9]|[A-Za-z0-9][ぁ-んァ-ヶ一-龠]", strip_marks(line)):
            unspaced.append(number)
        if is_list(line):
            if not in_list:
                list_items = []
            list_items.append((number, line.rstrip().endswith("。")))
        elif in_list and len({ended for _, ended in list_items}) == 2:
            minor = min((True, False), key=lambda flag: sum(ended == flag for _, ended in list_items))
            at = next(n for n, ended in list_items if ended == minor)
            add(at, "箇条書き", "句点" + ("あり" if minor else "なし"), "同じ箇条書きの中で、項目の終わりの句点がそろっているか")
        in_list = is_list(line)
        for left, right in ("「」", "『』", "（）", "【】", "()"):
            if line.count(left) != line.count(right) and not is_list(line):
                add(number, "記号", line, f"「{left}」と「{right}」の数が合っているか（行をまたぐ場合は問題ない）")

        if is_heading(line) or is_table(line):
            continue

        for sentence in sentences(strip_marks(line)):
            length = len(sentence)
            if length > max_length:
                add(number, "長さ", sentence, f"{length}字。論点が2つ以上ないか")
            ten = sentence.count("、")
            if ten > max_ten:
                add(number, "読点", sentence, f"読点が{ten}個。列挙でなければ減らせないか")
            if NO_COUNT.search(sentence):
                add(number, "助詞", sentence, "「の」が3つ以上続いていないか")
            if len(re.findall(r"(?:[ますたいだる])が、", sentence)) >= 2:
                add(number, "助詞", sentence, "「〜が、」が2回以上ないか")
            for match in re.finditer(r"[一-龠々]{7,}", sentence):
                if re.search(r"会社|法人|省庁|大学|組合|協会|委員会", match.group()):
                    continue
                add(number, "漢字", match.group(), f"漢字が{len(match.group())}字続く。助詞や動詞を補えないか")

            match = CONJUNCTION.match(sentence)
            if match:
                word = match.group(1)
                if previous_conjunction and previous_conjunction[0] == word:
                    add(number, "接続詞", sentence, f"直前の文も「{word}」で始まる（{previous_conjunction[1]}行目）")
                previous_conjunction = (word, number)
            else:
                previous_conjunction = None

            if is_list(raw) or raw.lstrip().startswith(">"):
                continue
            if POLITE_END.search(sentence):
                polite.append(number)
            elif PLAIN_END.search(sentence):
                plain_form.append(number)
            tail = re.sub(r"[。！？!?」』）)]+$", "", sentence)[-3:]
            ends.append((tail, number))

    for i in range(3, len(ends)):
        window = ends[i - 3 : i + 1]
        if len({tail for tail, _ in window}) == 1 and window[-1][1] - window[0][1] <= 8:
            if i < 4 or ends[i - 4][0] != window[0][0]:
                add(window[0][1], "文末", window[0][0], "同じ文末が4回以上続く。単調なら文をまとめられないか")

    for group in VARIANTS:
        used = [form for form in group if counts[form]]
        if len(used) > 1:
            detail = "、".join(f"「{form}」{counts[form]}回" for form in used)
            rare = min(used, key=lambda form: counts[form])
            add(where[rare][0], "表記ゆれ", rare, detail)
    for word in sorted(where):
        if word.endswith("ー") and word[:-1] in where and len(word) > 3:
            short = word[:-1]
            rare = min((word, short), key=lambda form: counts[form])
            add(where[rare][0], "表記ゆれ", rare, f"「{word}」{counts[word]}回、「{short}」{counts[short]}回")
    if polite and plain_form:
        minor, name = (plain_form, "だ・である") if len(polite) >= len(plain_form) else (polite, "です・ます")
        add(minor[0], "文体", name, f"です・ます {len(polite)}文、だ・である {len(plain_form)}文。少ないほうの行: {', '.join(map(str, minor[:10]))}")
    if spaced and unspaced:
        minor, name = (spaced, "空白あり") if len(spaced) <= len(unspaced) else (unspaced, "空白なし")
        add(minor[0], "表記ゆれ", name, f"英数字と日本語の間の空白: あり {len(spaced)}行、なし {len(unspaced)}行。少ないほうの行: {', '.join(map(str, minor[:10]))}")

    found.sort(key=lambda item: (item["line"], item["kind"]))
    return found


# ---------------------------------------------------------------- compare

NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
KANJI_NUMBER = re.compile(r"[一二三四五六七八九十百千万億]+(?=[つ人名件回日年月週時分秒円個台度割歳点章節社部か])")
LATIN = re.compile(r"[A-Za-z][A-Za-z0-9_.+#/-]*[A-Za-z0-9]|[A-Z]")
QUOTE = re.compile(r"「[^「」]+」|『[^『』]+』")
NAME = re.compile(r"[ァ-ヴー]{3,}")

MEANING: dict[str, list[str]] = {
    "否定": [r"ない(?!し)", r"なかっ", r"なく", r"なけれ", r"ません", r"ず(?=[、。にとつ]|$)", r"未(?=[一-龠])(?!来)", r"不(?=[一-龠])", r"禁止"],
    "推測、伝聞、見込み": [r"可能性", r"おそれ|恐れ", r"かもしれ", r"と思[いうわっ]", r"と考え", r"考えられ", r"思われ", r"見られ", r"見込", r"予定", r"らしい", r"よう(?:です|だ。|でし)", r"そう(?:です|だ。|でし)", r"はず", r"だろう|でしょう", r"推測|推定|推察", r"示唆", r"によると|によれば", r"おそらく|たぶん"],
    "条件、例外": [r"場合", r"とき|時は", r"限り", r"ただし", r"原則", r"以外", r"除[いくき]", r"なら", r"れば", r"(?<!も)たら(?!し)"],
    "範囲、程度": [r"以上", r"以下", r"以内", r"以降", r"以前", r"未満", r"超え|超(?=[^え])", r"[日月年週時分]後|[日月年週時分]前", r"まで", r"から", r"だけ|のみ", r"しか", r"少なくとも", r"最大|最小|最低|最高", r"すべて|全て", r"一部", r"ほとんど", r"(?<![予契規解制要節集])約|およそ|ほど|程度", r"など|等(?=[、。のをはがに])"],
    "頻度、時間": [r"必ず(?!しも)", r"必ずしも", r"常に|いつも", r"通常|普段", r"ことがあ[りる]", r"場合があ[りる]", r"時々|たまに", r"現時点|現在", r"毎[日週月年回]"],
    "義務、許可": [r"なければなら|必要(?:が|です|だ|で)", r"べき", r"てください", r"てもよ|ても構|てもかま", r"でき(?:る|ます|ない|ません)", r"禁[じず止]|てはいけ|てはなら", r"推奨|望まし"],
}


# 出力に出す語。正規表現のままでは読み取りにくいものだけを決める
LABELS = {
    r"ない(?!し)": "ない", r"ず(?=[、。にとつ]|$)": "〜ず", r"未(?=[一-龠])(?!来)": "未〜", r"不(?=[一-龠])": "不〜",
    r"おそれ|恐れ": "おそれ", r"と思[いうわっ]": "と思う", r"よう(?:です|だ。|でし)": "〜ようだ", r"そう(?:です|だ。|でし)": "〜そうだ",
    r"だろう|でしょう": "だろう、でしょう", r"推測|推定|推察": "推測、推定、推察", r"によると|によれば": "によると", r"おそらく|たぶん": "おそらく、たぶん",
    r"とき|時は": "とき", r"除[いくき]": "除く", r"れば": "〜れば", r"(?<!も)たら(?!し)": "〜たら",
    r"超え|超(?=[^え])": "超える", r"[日月年週時分]後|[日月年週時分]前": "〜後、〜前", r"だけ|のみ": "だけ、のみ",
    r"最大|最小|最低|最高": "最大、最小など", r"すべて|全て": "すべて", r"(?<![予契規解制要節集])約|およそ|ほど|程度": "約、ほど、程度", r"など|等(?=[、。のをはがに])": "など",
    r"必ず(?!しも)": "必ず", r"常に|いつも": "常に", r"通常|普段": "通常", r"ことがあ[りる]": "ことがある", r"場合があ[りる]": "場合がある", r"時々|たまに": "時々", r"現時点|現在": "現時点、現在", r"毎[日週月年回]": "毎〜",
    r"なければなら|必要(?:が|です|だ|で)": "なければならない、必要", r"てもよ|ても構|てもかま": "てもよい", r"でき(?:る|ます|ない|ません)": "できる", r"禁[じず止]|てはいけ|てはなら": "禁止、てはならない", r"推奨|望まし": "推奨、望ましい",
}


def tokens(pattern: re.Pattern[str], text: str) -> Counter[str]:
    return Counter(match.group() for match in pattern.finditer(text))


def changed(before: Counter[str], after: Counter[str]) -> dict[str, list[int]]:
    return {
        key: [before[key], after[key]]
        for key in sorted(set(before) | set(after))
        if before[key] != after[key]
    }


def code_blocks(text: str) -> Counter[str]:
    kept = {number for number, _ in body_lines(text)}
    lines = text.splitlines()
    return Counter(line.strip() for n, line in enumerate(lines, 1) if n not in kept and line.strip())


def compare(before: str, after: str) -> dict:
    result: dict = {}
    result["コードブロックとフロントマターの行"] = changed(code_blocks(before), code_blocks(after))
    result["行内のコード"] = changed(tokens(INLINE_CODE, before), tokens(INLINE_CODE, after))
    result["URL"] = changed(tokens(URL, before), tokens(URL, after))

    b = unicodedata.normalize("NFKC", "\n".join(plain(strip_marks(line)) for _, line in body_lines(before)))
    a = unicodedata.normalize("NFKC", "\n".join(plain(strip_marks(line)) for _, line in body_lines(after)))

    result["数値"] = changed(tokens(NUMBER, b), tokens(NUMBER, a))
    result["漢数字"] = changed(tokens(KANJI_NUMBER, b), tokens(KANJI_NUMBER, a))
    result["英字の語"] = changed(tokens(LATIN, b), tokens(LATIN, a))
    result["カタカナの語"] = changed(tokens(NAME, b), tokens(NAME, a))
    result["かぎ括弧の中"] = changed(tokens(QUOTE, b), tokens(QUOTE, a))
    for name, patterns in MEANING.items():
        before_count: Counter[str] = Counter()
        after_count: Counter[str] = Counter()
        for pattern in patterns:
            compiled = re.compile(pattern, re.M)
            label = LABELS.get(pattern, pattern)
            before_count[label] = len(compiled.findall(b))
            after_count[label] = len(compiled.findall(a))
        result[name] = changed(before_count, after_count)

    def size(text: str) -> int:
        return len(re.sub(r"\s", "", text))

    result["字数"] = {"原文": size(b), "直した文章": size(a)}
    return result


# ---------------------------------------------------------------- 出力

def print_scan(items: list[dict]) -> None:
    if not items:
        print("候補はありません。機械で見つからない誤り（ねじれ、係り受け、意味の矛盾）は読んで確かめてください。")
        return
    print(f"候補 {len(items)}件（誤りとは限らない。文脈を読んで決める）\n")
    for item in items:
        print(f"{item['line']}行目 [{item['kind']}] {item['text']}")
        print(f"    {item['note']}")


def print_compare(result: dict) -> None:
    size = result["字数"]
    ratio = size["直した文章"] / size["原文"] * 100 if size["原文"] else 0
    print(f"字数: {size['原文']} → {size['直した文章']}（{ratio:.0f}%）\n")
    any_change = False
    for name, diff in result.items():
        if name == "字数" or not diff:
            continue
        any_change = True
        print(f"[{name}]")
        for key, (old, new) in diff.items():
            print(f"    {key[:60]}: {old} → {new}")
    if any_change:
        print("\n意図した変更か、意味の変化かを一つずつ確かめてください。")
    else:
        print("数えた語句に増減はありません。")
    print("語順や助詞の変更による意味の変化は検出しません。原文と読み比べてください。")


def main() -> int:
    parser = argparse.ArgumentParser(description="日本語の文章を機械的に点検する")
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("scan", help="誤りや読みにくさの候補を出す")
    p.add_argument("file")
    p.add_argument("--max-length", type=int, default=80, help="これを超える文を候補にする（既定 80字）")
    p.add_argument("--max-ten", type=int, default=3, help="一文の読点がこれを超えると候補にする（既定 3個）")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("compare", help="原文と直した文章を比べる")
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        if args.command == "scan":
            items = scan(read_text(args.file), args.max_length, args.max_ten)
            if args.json:
                print(json.dumps(items, ensure_ascii=False, indent=2))
            else:
                print_scan(items)
        else:
            result = compare(read_text(args.before), read_text(args.after))
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print_compare(result)
    except (OSError, UnicodeDecodeError) as error:
        print(f"読み込めませんでした: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
