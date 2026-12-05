"""Unit tests for M1 iso_parser (offset-preserving normalization & ISO/GB decomposition)."""

from __future__ import annotations

import unittest

from bearing_query_hub.iso_parser.contracts import CharSpan
from bearing_query_hub.iso_parser.service import IsoParserService


class TestIsoParser(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = IsoParserService()

    def test_fullwidth_cjk_emoji_offset_mapping_trap_45(self) -> None:
        """TRAP-45: char-level offset map projects normalized bearing token back to exact raw slice."""
        raw = "急购🔧　ＳＫＦ　６２０５－２ＲＳＨ／Ｃ３（含税）"
        parsed = self.svc.parse(raw)
        self.assertFalse(parsed.degraded)
        self.assertIn("SKF", parsed.brand_hints)
        tok = parsed.primary_token
        self.assertIsNotNone(tok)
        assert tok is not None
        self.assertEqual(tok.text, "6205-2RSH/C3")
        # Exact raw substring reconstructed via preserved offset_map
        self.assertEqual(raw[tok.raw_span.start : tok.raw_span.end], "６２０５－２ＲＳＨ／Ｃ３")
        self.assertEqual(tok.raw_excerpt, "６２０５－２ＲＳＨ／Ｃ３")
        self.assertEqual(tok.structure.inner_mm, 25)
        self.assertEqual(tok.structure.seal_code, "2RS")
        self.assertEqual(tok.structure.clearance_code, "C3")

    def test_zero_width_and_repeated_hyphen_offset_alignment_trap_45(self) -> None:
        """TRAP-45: collapsing zero-width chars and double hyphens preserves exact raw boundaries."""
        raw = "老国标\u200b１８０２０５—备件 ＮＳＫ\u3000６３０６－－２ＲＳ"
        parsed = self.svc.parse(raw)
        self.assertEqual(len(parsed.tokens), 2)
        first, second = parsed.tokens[0], parsed.tokens[1]
        self.assertEqual(first.text, "180205")
        self.assertEqual(raw[first.raw_span.start : first.raw_span.end], "１８０２０５")
        self.assertEqual(second.text, "6306-2RS")
        self.assertEqual(raw[second.raw_span.start : second.raw_span.end], "６３０６－－２ＲＳ")

    def test_decompose_deep_groove_and_special_bore_sizes(self) -> None:
        s00 = self.svc.inspect_code("6200-2Z")
        self.assertEqual(s00.series_type, "deep_groove_ball")
        self.assertEqual(s00.inner_mm, 10)
        self.assertEqual(s00.seal_code, "2Z")

        s02 = self.svc.inspect_code("6302DDUC3")
        self.assertEqual(s02.inner_mm, 15)
        self.assertEqual(s02.seal_code, "2RS")
        self.assertEqual(s02.clearance_code, "C3")

    def test_decompose_roller_and_cylindrical_series(self) -> None:
        tapered = self.svc.inspect_code("HR30206J")
        self.assertEqual(tapered.series_type, "tapered_roller")
        self.assertEqual(tapered.inner_mm, 30)

        spherical = self.svc.inspect_code("22210EK/C3")
        self.assertEqual(spherical.series_type, "spherical_roller")
        self.assertEqual(spherical.inner_mm, 50)
        self.assertEqual(spherical.clearance_code, "C3")

        cyl = self.svc.inspect_code("NU206ECP")
        self.assertEqual(cyl.series_type, "cylindrical_roller")
        self.assertEqual(cyl.base_code, "NU206")
        self.assertEqual(cyl.inner_mm, 30)

    def test_legacy_gb_code_detection(self) -> None:
        legacy = self.svc.inspect_code("180205")
        self.assertTrue(legacy.is_legacy_gb)
        self.assertTrue(legacy.is_structural_bearing)
        self.assertEqual(legacy.seal_code, "2RS")
        self.assertEqual(legacy.inner_mm, 25)

    def test_degraded_null_empty_and_non_bearing_inputs(self) -> None:
        null_res = self.svc.parse(None)
        self.assertTrue(null_res.degraded)
        self.assertIn("null_or_non_string_query", null_res.warnings)

        blank_res = self.svc.parse("   \u3000\t\n ")
        self.assertTrue(blank_res.degraded)
        self.assertEqual(blank_res.normalized_text, "")

        bolt_res = self.svc.parse("不锈钢六角螺栓 M12x45 304材质")
        self.assertIn("non_bearing_hardware_keyword_detected", bolt_res.warnings)

    def test_highlight_and_span_validation(self) -> None:
        parsed = self.svc.parse("采购 FAG 6204-2ZR 两套")
        highlights = self.svc.highlight_raw_tokens(parsed)
        self.assertEqual(len(highlights), 1)
        self.assertEqual(highlights[0]["raw_excerpt"], "6204-2ZR")
        self.assertEqual(highlights[0]["seal_code"], "2Z")
        with self.assertRaises(ValueError):
            CharSpan(5, 2)


if __name__ == "__main__":
    unittest.main()
