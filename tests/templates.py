#!/usr/bin/env python3
"""Template rendering and weather recognition, without external requests."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from weather_template import WeatherTemplate, has_weather, load_template, strip_weather, weather_spans


VALUES = dict(t_min=22, t_max=26, at_min=32, at_max=36,
              h_min=70, h_max=90, w_min=5, w_max=9, emoji="🌧️🥵")
DEFAULT = ("温度: 22.00°C - 26.00°C  体感温度: 32.00°C - 36.00°C\n"
           "湿度: 70.00% - 90.00%  风速: 5.00 km/h - 9.00 km/h\n"
           "Not Powered By www.gearaut.com 🍚")
MOUNTAINS = "⛰️ 馒头峪 (767 m) • ⛰️ 萝芭地北尖 (1,146 m) • ⛰️ Yangtai Shan (1,276 m) | 🌐 summitbag.com"


class TemplateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="strava-template-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        shutil.copy2(ROOT / "config.default.json", root)
        config_root = patch("weather_template.ROOT", root)
        config_root.start()
        self.addCleanup(config_root.stop)

    def test_default_output_is_unchanged(self):
        self.assertEqual(load_template().render(VALUES), DEFAULT)

    def test_default_title_template_keeps_existing_behavior(self):
        from weather_template import TitleTemplate
        template = TitleTemplate("{title} {emoji}")
        for original in ("晨跑", "晨跑 🌞", "晨跑 ☀️ "):
            with self.subTest(original=original):
                self.assertEqual(template.render(original, "🌧️🥵"), "晨跑 🌧️🥵")
        self.assertEqual(template.render("晨跑 🌞", ""), "晨跑")
        self.assertEqual(template.render(" 晨跑 🌞", ""), " 晨跑")
        self.assertEqual(template.render("晨骑 🚴", "🌧️🥵"), "晨骑 🚴 🌧️🥵")

    def test_title_cleanup_preserves_long_symbol_runs_and_unicode_boundaries(self):
        from weather_template import TitleTemplate
        symbols = "🌞\u2003️‍☀" * 1000
        for source in ("{title} {emoji}", "跑步｜{title} {emoji}"):
            template = TitleTemplate(source)
            prefix = "跑步｜" if source.startswith("跑步｜") else ""
            for title, expected in ((symbols + "路线", symbols + "路线"),
                                    ("路线" + symbols, "路线"),
                                    (symbols, ""), ("路线\n" + symbols, "路线")):
                with self.subTest(source=source, title_end=title[-8:]):
                    self.assertEqual(template.render(title, ""), prefix + expected)

    def test_custom_title_template_is_idempotent_and_updates_emoji(self):
        from weather_template import TitleTemplate
        for source in ("{emoji} | {title} · 跑步", "跑步｜{title} {emoji}", "{title}", "{{路线}} {title} {emoji}"):
            with self.subTest(source=source):
                template = TitleTemplate(source)
                first = template.render("晨跑 🌞", "🌧️🥵")
                self.assertEqual(template.render(first, "🌧️🥵"), first)
                self.assertEqual(template.render(first, "🌙"), template.render("晨跑", "🌙"))
        empty = TitleTemplate("{emoji} | {title}")
        self.assertEqual(empty.render(empty.render("晨跑", ""), ""), "| 晨跑")

    def test_custom_title_preserves_fixed_symbols_on_both_edges(self):
        from weather_template import TitleTemplate
        cases = (("{emoji} ☀ {title} 🌞", "🌙☀晨跑🌞", "🥵 ☀ 晨跑 🌞"),
                 ("{emoji} {title} ☀", "🌙 ☀", "🥵  ☀"),
                 ("{{🌞}} {title} ☀ {emoji}", "{🌞}晨跑☀🌙", "{🌞} 晨跑 ☀ 🥵"),
                 ("{emoji} | {title} · 跑步", "🌙\t|\t路线\n甲\t·跑步", "🥵 | 路线\n甲 · 跑步"))
        for source, title, expected in cases:
            self.assertEqual(TitleTemplate(source).render(title, "🥵"), expected)

    def test_custom_title_handles_long_unmatched_whitespace(self):
        # Bound a runaway regex in a child process without timing normal rendering.
        code = """
from weather_template import TitleTemplate
title = "合成" + " " * 4000 + "路"
print(TitleTemplate("{title} {emoji} | 跑步").render(title, "🌞"))
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True,
                                text=True, stdout=subprocess.PIPE, timeout=5)
        self.assertEqual(result.stdout, "合成" + " " * 4000 + "路 🌞 | 跑步\n")

    def test_disabled_title_preserves_the_complete_original(self):
        from weather_template import render_title
        import weather_template
        local = weather_template.ROOT / "config.local.json"
        local.write_text('{"title": {"enabled": false}}')
        self.assertEqual(render_title("晨跑 🏔️", "🌧️"), "晨跑 🏔️")

    def test_custom_precision_emoji_and_escaped_braces(self):
        template = WeatherTemplate("{{天气}} {emoji}\n气温 {t_min:.1f}～{t_max:.0f}°C\n风 {w_max} km/h\n")
        self.assertEqual(template.render(VALUES), "{天气} 🌧️🥵\n气温 22.0～26°C\n风 9.00 km/h")

    def test_invalid_templates_fail_with_readable_errors(self):
        for source in ("", "   ", "{unknown}", "气温 {t_min.real}", "气温 {t_min[0]}",
                       "气温 {t_min!r}", "气温 {t_min:{t_max}}", "气温 {t_min:.1000f}",
                       "天气 {emoji:.2f}", "气温 {t_min", "{t_min}"):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "模板"):
                WeatherTemplate(source)

    def test_missing_or_invalid_utf8_file_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "weather.txt"
            with self.assertRaisesRegex(ValueError, "模板"):
                load_template(path)
            path.write_bytes(b"\xff")
            with self.assertRaisesRegex(ValueError, "模板"):
                load_template(path)

    def test_domain_or_current_template_recognizes_existing_weather(self):
        template = WeatherTemplate("天气 {emoji}\n气温 {t_min:.1f}～{t_max:.1f}°C")
        self.assertTrue(has_weather("旧格式 www.gearaut.com 已添加", template))
        for newline in ("\n", "\r\n"):
            description = newline.join(("原备注", "天气 🌙💨🥶", "气温 -2.5～0.0°C", "后记"))
            self.assertTrue(has_weather(description, template))
            self.assertEqual(strip_weather(description, template).splitlines(), ["原备注", "后记"])
        self.assertFalse(has_weather("原备注\n气温 20°C", template))

    def test_weather_presence_stops_after_the_first_complete_block(self):
        template = WeatherTemplate("气温 {t_min:.1f}°C")
        description = "气温 20.0°C\n" * 100
        first = template.pattern.search(description)

        def matches(text):
            yield first
            self.fail("天气存在性判断应在首个完整块后结束")

        with patch.object(template, "pattern", wraps=template.pattern) as pattern:
            pattern.finditer.side_effect = matches
            self.assertTrue(has_weather(description, template))

    def test_weather_presence_keeps_domain_shortcut_and_template_errors(self):
        with patch("weather_template.load_template", side_effect=ValueError("模板错误")):
            self.assertTrue(has_weather("原备注 www.gearaut.com"))
            with self.assertRaisesRegex(ValueError, "模板错误"):
                has_weather("")

    def test_template_literals_are_matched_literally_and_on_whole_lines(self):
        template = WeatherTemplate("天气[自定义].* {t_min:.1f}°C")
        self.assertTrue(has_weather("备注\n天气[自定义].* 2.0°C\n后记", template))
        self.assertFalse(has_weather("天气自定义 anything 2.0°C", template))
        self.assertFalse(has_weather("引用：天气[自定义].* 2.0°C", template))

    def test_adjacent_fields_keep_valid_splits_and_surrounding_notes(self):
        from peaks import update_peak_line
        template = WeatherTemplate("天气 {t_min}{t_max}°C\n{emoji}{emoji} 完")
        invalid = "天气 1.2°C\n🌞🌞 完\n"
        self.assertFalse(has_weather(invalid, template))
        for values in ("-1.20-3.40", "1.23", "１２"):
            block = f"天气 {values}°C\r\n🌧️🥵 完"
            desc = invalid + block + "\r\n后记"
            self.assertTrue(has_weather(desc, template))
            self.assertEqual(strip_weather(desc, template), invalid + "后记")
            expected = invalid.rstrip("\n") + "\r\n新峰\r\n" + block + "\r\n后记"
            self.assertEqual(update_peak_line(desc, "新峰", template), expected)

    def test_adjacent_fields_reject_long_near_matches(self):
        code = """
from weather_template import WeatherTemplate, has_weather, strip_weather
for field, value in (("{t_min}", "1"), ("{emoji}", "🌙"), ("{t_min}1", "1"), ("{emoji}🌙", "🌙")):
    template = WeatherTemplate("天气 " + field * 4 + "!")
    note = "天气 " + value * 4000 + "?"
    print(has_weather(note, template), strip_weather(note, template) == note)
"""
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True,
                                text=True, stdout=subprocess.PIPE, timeout=5)
        self.assertEqual(result.stdout.splitlines(), ["False True"] * 4)

    def test_legacy_and_custom_blocks_are_removed_without_eating_notes(self):
        template = WeatherTemplate("气温 {t_min:.1f}～{t_max:.1f}°C")
        for signature in ("Powered By www.gearaut.com", "Not Powered By www.gearaut.com 👻",
                          "Powered By QWeather (www.qweather.com)"):
            legacy = "温度: 10°C - 12°C\n湿度: 60% - 70%\n" + signature
            description = "原备注\n" + legacy + "\n后记\n气温 1.0～2.0°C\nhttps://summitbag.com/example"
            self.assertEqual(strip_weather(description, template), "原备注\n后记\nhttps://summitbag.com/example")

    def test_removing_many_blocks_copies_notes_in_one_pass(self):
        class CountedDescription(str):
            copied_characters = 0

            def __getitem__(self, key):
                result = super().__getitem__(key)
                if isinstance(key, slice):
                    type(self).copied_characters += len(result)
                return type(self)(result)

            def __add__(self, other):
                return type(self)(super().__add__(other))

        template = WeatherTemplate("气温 {t_min:.1f}°C")
        for newline in ("\n", "\r\n"):
            notes = "合成备注" * 1000 + newline
            description = CountedDescription(notes + ("气温 20.0°C" + newline) * 20 + "后记")
            CountedDescription.copied_characters = 0
            self.assertEqual(strip_weather(description, template), notes + "后记")
            self.assertLessEqual(CountedDescription.copied_characters, len(description) * 2)

    def test_legacy_english_gearaut_block_is_removed(self):
        # 2023 年 gearaut 英文旧格式与我方中文块并存时，两块都要能定位剥掉
        english = ("Temperature: 20°C - 12°C\r\nFeels Like: 19.60°C - 12.10°C\r\n"
                   "Humidity: 55% - 100%\r\nWind Speed: 6.12 km/h - 2.52 km/h\r\n"
                   "Powered By www.gearaut.com")
        description = "原备注\n" + english + "\n" + DEFAULT
        self.assertEqual(strip_weather(description, load_template()), "原备注")

    def test_unlocatable_domain_block_is_not_deleted_or_duplicated(self):
        with self.assertRaisesRegex(ValueError, "无法定位"):
            strip_weather("重要备注\n旧天气布局 www.gearaut.com\n后记", load_template())

    def test_spans_delimit_only_the_weather_for_reordering(self):
        template = WeatherTemplate("气温 {t_min}°C")
        description = "备注\n气温 20.00°C\n后记\nhttps://summitbag.com/example"
        spans = weather_spans(description, template)
        self.assertEqual(len(spans), 1)
        start, end = spans[0]
        self.assertEqual(description[start:end], "气温 20.00°C")


if __name__ == "__main__":
    unittest.main()
