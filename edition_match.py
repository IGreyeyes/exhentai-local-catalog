"""Identify candidate editions without conflating works, translations or revisions."""
from difflib import SequenceMatcher
from functools import lru_cache
import html
import re
import unicodedata
import zlib


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC",html.unescape(value or "")).casefold().split())


# Keep chapter numbers, edition labels and unknown brackets. Only discard known
# event, translation and credit decorations when building the secondary key.
EVENT = re.compile(r"^\s*[\[(](?:c\d{2,3}|comi(?:ket|tia)\s*\d+|comic1☆?\d+|例大祭\s*\d+)[\])]\s*")
CREDIT = re.compile(r"[\[【(]([^\[\]【】()]{1,100})[\]】)]")
LANGUAGE = re.compile(r"^(?:chinese|english|japanese|korean|中文|中国翻訳|汉化|漢化|翻译|翻譯)$")
TRANSLATOR = re.compile(r"(?:[汉漢]化[组組]?|翻[译譯组組]|scanlations?|\btranslated by\b|中字|中國翻譯)")
NON_WORD = re.compile(r"[\W_]+")
REVISION = re.compile(r"(?<![a-z])(?:v(?:er\.?\s*)?\d+(?:\.\d+)?|rev(?:ision)?\.?\s*\d*|"
                      r"uncensored|decensored|censored|revised|remaster(?:ed)?|full colou?r|digital)"
                      r"(?![a-z])|修正[版本]|修订[版本]|修訂[版本]|加笔|加筆|無修正|无修正|全彩")
CHAPTER = re.compile(r"(?:\b(?:ch(?:apter)?|vol(?:ume)?|part|ep(?:isode)?)\.?\s*|第\s*)"
                     r"(\d+(?:\.\d+)?)|(\d+)\s*[話话章节巻卷]")
DIGITS = re.compile(r"\d+")
SIMPLE = re.compile(r"^[a-z0-9\u3400-\u9fff ]+$")


def _clean(title):
    if not title or SIMPLE.fullmatch(title):
        return title.replace(" ", "")
    title = EVENT.sub("", title)

    def credit(m):
        label = m[1].strip()
        if LANGUAGE.fullmatch(label) or TRANSLATOR.search(label):
            return ""
        # A leading bracket usually contains an artist. Never strip a number
        # or a revision here. Creator agreement is still required to auto-link.
        if not m.start() and m[0][0] in "[【" and not DIGITS.search(label) and not REVISION.search(label):
            return ""
        return m[0]

    return NON_WORD.sub("", CREDIT.sub(credit, title))


def lookup_key(title, pages):
    """A bounded candidate bucket only. A shared hash never authorizes a link."""
    if not title or not pages:
        return None
    key = _clean(title)
    if not key:
        return None
    if len(key) >= 12:
        key = key[:4] + "|" + key[-2:] + "|" + ",".join(DIGITS.findall(key))
    return zlib.crc32(key.encode(), int(pages))


def review_key(title):
    """Group related editions for *review*. Page differences are checked separately."""
    if not title:
        return None
    if not SIMPLE.fullmatch(title) or any(mark in title for mark in ("第", "ch", "vol", "part", "ep", "话", "話", "卷", "巻", "v")):
        base = CHAPTER.sub("", REVISION.sub("", title))
        if base != title:
            return lookup_key(base, 1) or lookup_key(title, 1)
    return lookup_key(title, 1)


@lru_cache(maxsize=8192)
def _names(value):
    return frozenset(normalize(s) for s in (value or "").split(",")) - {
        "", "none", "n/a", "unknown", "translated", "rewrite"}


@lru_cache(maxsize=8192)
def _credits(tags):
    def values(prefix):
        return frozenset(normalize(t[len(prefix):]) for t in tags if t.startswith(prefix)) - {
            "", "none", "n/a", "unknown", "translated", "rewrite"}
    return values("language:"), values("artist:"), values("group:")


def _versions(title):
    return (tuple(REVISION.findall(title)), tuple(a or b for a, b in CHAPTER.findall(title)))


def _differences(a, b):
    ar, ac = _versions(a)
    br, bc = _versions(b)
    if ac != bc:
        return "chapter"
    if ar != br:
        return "revision"
    if DIGITS.findall(_clean(a)) != DIGITS.findall(_clean(b)):
        return "number"
    return ""


def _translators(title):
    return {NON_WORD.sub("", m[1]) for m in CREDIT.finditer(title)
            if TRANSLATOR.search(m[1]) and not LANGUAGE.fullmatch(m[1])}


def _titles(en, jp, title, original):
    """Return the evidence and whether a visible edition conflict was found."""
    direct = bool(en and en == title or jp and jp == original)
    both = bool(en and jp and en != jp and en == title and jp == original)
    if both:
        return "双标题一致", True, False
    clean = similar = conflict = False
    for a, b in ((en, title), (jp, original)):
        if not a or not b or a == b:
            continue
        left, right = _clean(a), _clean(b)
        if _versions(a) != _versions(b):
            conflict = True
        if not left or not right:
            continue
        if DIGITS.findall(left) != DIGITS.findall(right):
            conflict = True
        elif left == right and len(left) >= 3:
            clean = True
        elif (min(len(left), len(right)) >= 8 and max(len(left), len(right)) <= 512
              and abs(len(left) - len(right)) <= max(len(left), len(right)) * .15
              and SequenceMatcher(None, left, right, autojunk=False).ratio() >= .88):
            similar = True
    left_groups = _translators(en) | _translators(jp)
    right_groups = _translators(title) | _translators(original)
    if left_groups and right_groups and left_groups.isdisjoint(right_groups):
        conflict = True
    if direct:
        return "标题一致", False, conflict
    if clean and not conflict:
        return "去除活动名、署名或符号后标题一致", False, False
    if similar and not conflict:
        return "标题相似", False, False
    if conflict:
        for a, b in ((en, title), (jp, original)):
            if not a or not b:
                continue
            left, right = (_clean(CHAPTER.sub("", REVISION.sub("", t))) for t in (a, b))
            if left and left == right:
                return "同系列标题", False, True
    return "", False, conflict


def assess(en, jp, pages, tags, native, *, explain=False):
    """Classify one pair. Possible candidates remain independent until confirmed."""
    title, original, count, lang, artist, circle = native
    title, original = title or "", original or ""
    evidence, both, conflict = _titles(en, jp, title, original)
    language, artists, groups = _credits(tuple(tags))
    languages, authors, circles = _names(lang), _names(artist), _names(circle)
    creator = bool(artists & authors or groups & circles)
    matching_language = bool(language and language == languages)
    mismatch = (pages != count or conflict or language and not matching_language
                or artists and authors and not artists & authors
                or groups and circles and not groups & circles)
    supported = bool(matching_language and (creator or both) or
                     not language and languages == {"japanese"} and both and creator)
    eligible = bool(evidence and not mismatch and pages)
    strong = eligible and supported and evidence != "标题相似"
    if not explain:
        return bool(evidence), eligible, strong, bool(evidence and conflict and matching_language and creator)
    issues = []
    details = [evidence or "标题不同"]
    if not evidence:
        issues.append("title")
    if not pages or not count:
        issues.append("missing")
        details.append("缺少页数")
    elif pages != count:
        issues.append("pages")
        details.append(f"相差 {abs(pages-count)} 页")
    else:
        details.append("页数一致")
    if conflict:
        for left, right in ((en,title), (jp,original)):
            if left and right and left != right and (difference := _differences(left, right)):
                if difference not in issues:
                    issues.append(difference)
                    details.append({"chapter":"章节不同", "number":"编号不同", "revision":"修订版本不同"}[difference])
        left_groups = _translators(en) | _translators(jp)
        right_groups = _translators(title) | _translators(original)
        if left_groups and right_groups and left_groups.isdisjoint(right_groups):
            issues.append("translator")
            details.append("翻译组不同")
    if not matching_language:
        issues.append("language" if language and languages else "missing")
    details.append("语言一致" if matching_language else
                   "语言不同" if language and languages else "语言信息不全")
    for label, left, right in (("作者", artists, authors), ("社团", groups, circles)):
        if left and right:
            details.append(label + ("一致" if left & right else "不同"))
            if not left & right:
                issues.append("artist" if label == "作者" else "circle")
    if not creator and not (artists and authors or groups and circles):
        details.append("缺少共同署名")
        issues.append("missing")
    if set(issues) - {"pages","missing"}:
        grade = "conflict"
    elif "missing" in issues:
        grade = "missing"
    elif "pages" in issues:
        grade = "pages"
    else:
        grade = "high" if strong else "similar"
    return {"confidence": "高" if grade == "high" else "需核对" if grade != "conflict" else "低",
            "grade":grade, "issues":list(dict.fromkeys(issues)), "evidence":details}


def evaluate(row, tags, pool):
    en, jp, pages = row
    en, jp = normalize(en), normalize(jp)
    candidates, choices, conflicts = [], [], []
    for nid, native in pool:
        found, eligible, strong, conflict = assess(en, jp, pages, tags, native)
        if conflict:
            conflicts.append(nid)
        if found:
            candidates.append(nid)
        if eligible:
            choices.append((nid, strong))
    if len(choices) == 1 and choices[0][1]:
        return choices[0][0], "自动匹配", candidates
    # A conflicting shared translation occupies the same candidate slot, so
    # the other side of a many-to-one ambiguity cannot win by elimination.
    if not choices and len(conflicts) == 1:
        return conflicts[0], "标题对应不同章节或版本", candidates
    reason = "有多个相近版本" if len(choices) > 1 else "版本信息不足或不一致"
    return None, reason, candidates
