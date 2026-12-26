"""Render activity titles and weather templates; locate weather description blocks."""

from pathlib import Path
import re
from string import Formatter

from project_config import load_config, title_template_parts


ROOT = Path(__file__).resolve().parent
NUMERIC_FIELDS = frozenset(("t_min", "t_max", "at_min", "at_max", "h_min", "h_max", "w_min", "w_max"))
WEATHER_EMOJIS = ("⛈️", "❄️", "🌧️", "🌫️", "🌙", "☁️", "⛅", "🌞", "💨", "🥵", "🥶")
NUMBER = r"-?\d+(?:\.\d+)?"
DIGIT = re.compile(r"\d")
EMOJI = re.compile("(?:" + "|".join(re.escape(emoji) for emoji in WEATHER_EMOJIS) + ")")
EMOJI_PATTERN = EMOJI.pattern + "+"
# Legacy layouts have a known start and signature; never span arbitrary notes.
LEGACY_BLOCK = re.compile(
    r"^(?:温度:[^\r\n]*\r?\n(?:湿度:[^\r\n]*\r?\n)?"
    r"(?:Not Powered By www\.gearaut\.com [🍚👻]|Powered By "
    r"(?:www\.gearaut\.com|QWeather \(www\.qweather\.com\)))"
    # 2023 年 gearaut 英文旧格式：四行英文标签 + Powered By 落款
    r"|Temperature:[^\r\n]*\r?\nFeels Like:[^\r\n]*\r?\n"
    r"Humidity:[^\r\n]*\r?\nWind Speed:[^\r\n]*\r?\n"
    r"Powered By www\.gearaut\.com)[ \t]*\r?$", re.M,
)
# Preserve the previous title cleanup behavior for the default template.
TITLE_EMOJI_CHARACTERS = r'[\s️‍☀-➿\U0001F300-\U0001F5FF\U0001F900-\U0001F9FF]'
TITLE_EMOJI_TAIL = re.compile(TITLE_EMOJI_CHARACTERS + r'+$')
# Try only the start of each symbol run to avoid repeated suffix scans.
TITLE_EMOJI_CLEANUP = re.compile(r'(?<!' + TITLE_EMOJI_CHARACTERS + ')' + TITLE_EMOJI_TAIL.pattern)


def _title_edge(tokens):
    # Spaces need no separate match next to emoji, which already include whitespace.
    spaces, symbols = r"[ \t]*", TITLE_EMOJI_CHARACTERS + "*"
    pattern = []
    for token in tokens:
        if token is None:
            if pattern and pattern[-1] == spaces:
                pattern.pop()
            pattern.append(symbols)
        elif token.isspace():
            if not pattern or pattern[-1] not in (spaces, symbols):
                pattern.append(spaces)
        else:
            pattern.append(re.escape(token))
    return re.compile("".join(pattern))


class TitleTemplate:
    def __init__(self, source):
        self.parts = title_template_parts(source)
        self.legacy_layout = source.strip() == "{title} {emoji}"
        if self.legacy_layout:
            return
        prefix, suffix = [], []
        edge = prefix
        for literal, field, _, _ in self.parts:
            edge.extend(part for part in re.split(r"([ \t]+)", literal) if part)
            if field == "title":
                edge = suffix
            elif field == "emoji":
                edge.append(None)
        self.prefix = _title_edge(prefix)
        # Reverse the suffix so both edges are anchored, with no search across the title.
        self.suffix = _title_edge(token[::-1] if token else token for token in reversed(suffix))
        self.emoji_first = None in prefix

    def _unwrap(self, title):
        # Reserve the fixed edge before letting the emoji consume overlapping symbols.
        if self.emoji_first:
            tail = self.suffix.match(title[::-1])
            head = tail and self.prefix.match(title, 0, len(title) - tail.end())
        else:
            head = self.prefix.match(title)
            tail = head and self.suffix.match(title[::-1], 0, len(title) - head.end())
        return title[head.end():len(title) - tail.end()] if head and tail else title

    def render(self, title, emoji):
        if self.legacy_layout:
            base = TITLE_EMOJI_CLEANUP.sub("", title)
            return (base + " " + emoji).strip() if emoji else base
        base = self._unwrap(title)
        values = {"title": TITLE_EMOJI_CLEANUP.sub("", base), "emoji": emoji.strip()}
        return "".join(literal + (values[field] if field else "")
                       for literal, field, _, _ in self.parts).strip()


def render_title(title, emoji, config=None):
    config = config if config is not None else load_config(ROOT)["title"]
    if not config["enabled"]:
        return title
    return TitleTemplate(config["template"]).render(title, emoji)


# 越野跑中文时段标题译成英文：越野跑（上午） 🌞 → Morning Trail Run 🌞。
# 只认「越野跑（时段）」开头的格式，括号后内容（天气符号等）原样保留；
# 不在表里的时段不翻译，避免猜错。
TRAILRUN_TIME_EN = {
    "凌晨": "Early Morning", "清晨": "Early Morning",
    "早上": "Morning", "早晨": "Morning", "上午": "Morning",
    "中午": "Midday",
    "下午": "Afternoon", "午后": "Afternoon",
    "傍晚": "Evening", "晚上": "Evening",
    "夜晚": "Night", "夜间": "Night", "深夜": "Late Night",
}
TRAILRUN_TITLE_PATTERN = re.compile(r"^越野跑[（(]([^）)]+)[）)]\s*(.*)$", re.S)


def translate_trailrun_title(title, sport_type):
    if str(sport_type) != "TrailRun":
        return title
    matched = TRAILRUN_TITLE_PATTERN.match(title.strip())
    if not matched:
        return title
    english = TRAILRUN_TIME_EN.get(matched.group(1).strip())
    if english is None:
        return title
    translated = f"{english} Trail Run"
    rest = matched.group(2).strip()
    return f"{translated} {rest}" if rest else translated


def _weather_literal(literal):
    return r"\r?\n".join(re.escape(line) for line in literal.split("\n"))


def _ambiguous_boundary(left, literal, right):
    # Two adjacent fields of the same type can share digits or emoji with the separator.
    if left == right == "emoji":
        return not literal or literal.startswith(WEATHER_EMOJIS)
    if left in NUMERIC_FIELDS and right in NUMERIC_FIELDS:
        return not literal or literal[0].isdecimal() or literal.startswith(".")
    return False


def _run_ends(text, starts, token):
    # Once two splits reach the same end within this field, their continuations coincide.
    ends = set()
    for pos in starts:
        while match := token.match(text, pos):
            pos = match.end()
            if pos in ends:
                break
            ends.add(pos)
    return ends


def _adjacent_spans(text, steps):
    # Start on whole lines, advancing past a match just as finditer does.
    start = 0
    while start < len(text):
        positions = {start}
        for literal, field in steps:
            if literal.pattern:
                positions = {m.end() for pos in positions if (m := literal.match(text, pos))}
            if not positions:
                break
            if field == "emoji":
                positions = _run_ends(text, positions, EMOJI)
            elif field:
                # Same grammar as NUMBER, retaining all possible integer and decimal ends.
                signed = (p + 1 if text.startswith("-", p) else p for p in positions)
                positions = _run_ends(text, signed, DIGIT)
                fractions = (p + 1 for p in positions if text.startswith(".", p))
                positions.update(_run_ends(text, fractions, DIGIT))
        if positions:
            end = max(positions)
            yield start, end
            start = end
        newline = text.find("\n", start)
        if newline < 0:
            break
        start = newline + 1


class WeatherTemplate:
    def __init__(self, source):
        source = source.replace("\r\n", "\n").strip()
        try:
            parts = list(Formatter().parse(source))
        except ValueError as error:
            raise ValueError(f"天气模板括号格式错误：{error}") from None
        if not source or not any(literal.strip() for literal, *_ in parts):
            raise ValueError("天气模板不能为空，且须包含固定文案以识别天气块")
        pattern = []
        self.parts = []
        adjacent = False
        for literal, field, spec, conversion in parts:
            pattern.append(_weather_literal(literal))
            if field is not None:
                if field not in NUMERIC_FIELDS and field != "emoji":
                    raise ValueError(f"天气模板包含未知字段：{field}")
                if conversion is not None or (field == "emoji" and spec) or (
                        field in NUMERIC_FIELDS and spec and not re.fullmatch(r"\.[0-6]f", spec)):
                    raise ValueError(f"天气模板字段 {field} 的格式无效，数值支持 .0f 至 .6f")
                pattern.append(EMOJI_PATTERN if field == "emoji" else NUMBER)
                if self.parts and _ambiguous_boundary(self.parts[-1][1], literal, field):
                    adjacent = True
            self.parts.append((literal, field, spec))
        self.pattern = re.compile("^" + "".join(pattern) + r"\r?$", re.M)
        self._steps = None
        if adjacent:
            self._steps = [(re.compile(_weather_literal(literal)), field) for literal, field, _ in self.parts]
            self._steps.append((re.compile(r"\r?$", re.M), None))

    def spans(self, text):
        if self._steps:
            return _adjacent_spans(text, self._steps)
        return map(re.Match.span, self.pattern.finditer(text))

    def first_start(self, text):
        if self._steps:
            return next((start for start, _ in self.spans(text)), None)
        match = self.pattern.search(text)
        return match.start() if match else None

    def render(self, values):
        output = []
        for literal, field, spec in self.parts:
            output.append(literal)
            if field is not None:
                output.append(values[field] if field == "emoji" else format(values[field], spec or ".2f"))
        return "".join(output)


def load_template(path=None):
    config = load_config(ROOT)["weather"]
    selected = path or config["template_file"]
    if not selected:
        return WeatherTemplate(config["template"])
    selected = Path(selected)
    if not selected.is_absolute():
        selected = ROOT / selected
    try:
        source = selected.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ValueError(f"无法读取 UTF-8 天气模板：{selected}") from None
    return WeatherTemplate(source)


def weather_spans(description, template=None):
    template = template if template is not None else load_template()
    # Keep the two ordered runs for list.sort. Merging overlaps also removes duplicates.
    spans = [match.span() for match in LEGACY_BLOCK.finditer(description or "")]
    spans.extend(template.spans(description or ""))
    spans.sort()
    merged = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def first_weather_start(description, template=None):
    template = template if template is not None else load_template()
    start = template.first_start(description)
    legacy = LEGACY_BLOCK.search(description)
    if legacy and (start is None or legacy.start() < start):
        return legacy.start()
    return start


def has_weather(description, template=None):
    description = description or ""
    if "www.gearaut.com" in description:
        return True
    template = template if template is not None else load_template()
    return template.first_start(description) is not None or bool(LEGACY_BLOCK.search(description))


def strip_weather(description, template=None):
    description = description or ""
    remaining = []
    offset = 0
    for start, end in weather_spans(description, template):
        remaining.append(description[offset:start])
        # Consume only the removed block's newline, preserving surrounding text.
        if description[end:end + 2] == "\r\n":
            end += 2
        elif description[end:end + 1] == "\n":
            end += 1
        offset = end
    remaining.append(description[offset:])
    description = "".join(remaining)
    if "www.gearaut.com" in description:
        raise ValueError("检测到 www.gearaut.com，但无法定位旧天气块；请使用原模板或手动清理旧天气后重试")
    return description.strip()


def reorder_summitbag(description, template=None, enabled=True):
    """Place mountain data after handwritten prefixes and before the weather."""
    if not enabled or not description:
        return description
    spans = weather_spans(description, template)
    if not spans:
        return description
    newline = "\r\n" if "\r\n" in description else "\n"
    remaining, mountains = [], []
    offset, insertion = 0, 0
    first_start, first_end = spans[0]
    span_index = 0
    prefix_mountain, needs_move = False, False
    for line in description.splitlines(keepends=True):
        end = offset + len(line)
        if offset == first_start:
            insertion = len(remaining)
        # Both lines and merged weather blocks are ordered and non-overlapping.
        while span_index < len(spans) and spans[span_index][1] <= offset:
            span_index += 1
        inside_weather = span_index < len(spans) and spans[span_index][0] < end
        text = line.strip()
        is_mountain = False
        if not inside_weather and (text.startswith(("⛰", "🏔")) or "summitbag.com" in text):
            elevation = re.search(r"[（(]\s*\d[\d,.]*\s*(?:m|米)\s*[）)]", text)
            summit_link = re.fullmatch(r"(?:🌐\s*)?(?:https?://)?(?:www\.)?summitbag\.com(?:[/?#]\S*)?", text)
            is_mountain = bool(summit_link or elevation)
        if is_mountain:
            mountains.append(line if line.endswith("\n") else line + newline)
            if offset >= first_end:
                needs_move = True
            else:
                prefix_mountain = True
        else:
            if offset < first_start and text and prefix_mountain:
                needs_move = True
            remaining.append(line)
        offset = end
    if not needs_move:
        return description
    result = "".join(remaining[:insertion] + mountains + remaining[insertion:]).rstrip("\r\n")
    return result + (newline if description.endswith("\n") else "")
