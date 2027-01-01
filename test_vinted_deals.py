import importlib.util
import os
import sys
import types
import unittest

sys.dont_write_bytecode = True


def _load_vinted_deals():
    stub = types.ModuleType("api_quota_tracker")

    class _DummyQuota:
        def __init__(self, *a, **kw):
            pass

        def get_today_apify_calls(self, *a, **kw):
            return 0

        def should_send_daily_summary(self, *a, **kw):
            return False

        def record_ai(self, *a, **kw):
            pass

        def record_direct(self, *a, **kw):
            pass

        def save(self):
            pass

    stub.QuotaTracker = _DummyQuota
    stub.fetch_apify_limits = lambda token: None
    sys.modules["api_quota_tracker"] = stub

    os.environ.setdefault("VINTED_BOT_TOKEN", "123:test")
    os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
    os.environ.setdefault("APIFY_API_TOKEN", "ap_test")
    os.environ.setdefault("GEMINI_API_KEY", "gem_test")
    os.environ["DRY_RUN"] = "true"

    spec = importlib.util.spec_from_file_location("vinted_deals_under_test", "vinted_deals.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


vd = _load_vinted_deals()


def _valid_audit(**overrides):
    base = {
        "approved": True,
        "score": 8,
        "category": "top",
        "material_confirmed": "100% algodão",
        "synthetic_pct": 0,
        "size_tag_visible": True,
        "label_size_raw": "L",
        "collar_size_eu": None,
        "lacoste_size_num": None,
        "pants_label_size": None,
        "pants_waist_w_equiv": None,
        "label_size_mismatch": False,
        "has_collar_label": True,
        "composition_text": "100% algodão",
        "has_readable_care_label": True,
        "has_full_front": True,
        "has_full_back": True,
        "has_qr_code": False,
        "has_tommy_legacy_url": False,
        "is_uniqlo_letter_waist_pants": False,
        "production_year": 2023,
        "is_old_collection": False,
        "has_visible_defect_or_fade": False,
        "is_womenswear_suspected": False,
        "is_polo": False,
        "is_short_sleeve_shirt": False,
        "disallowed_pattern": False,
        "has_measurements": True,
        "chest_cm": 56.0,
        "length_cm": 73.0,
        "shoulder_cm": 45.0,
        "outseam_cm": None,
        "waist_flat_cm": None,
        "thigh_flat_cm": None,
        "verdict": "100% algodão confirmado na etiqueta interior, tamanho L nítido, sem defeitos.",
        "fit_note": "Medidas dentro do alvo (56 cm peito, 73 cm comprimento).",
        "styling_note": "Combina com chinos bege ou ganga escura; ideal para smart casual.",
    }
    base.update(overrides)
    return base


class TestVintedDealsAuditHardening(unittest.TestCase):
    def test_photo_selection_10_photos_includes_9_and_10_and_caption_pair(self):
        urls = [f"https://images1.vinted.net/t/item/f800/photo_{i:02d}.jpg" for i in range(1, 11)]
        self.assertEqual(vd.MAX_AUDIT_PHOTOS, 10)
        selected_10 = vd.select_audit_photo_urls(urls)
        self.assertEqual(len(selected_10), 10)
        self.assertIn(urls[8], selected_10)  # 9.ª foto (etiqueta de data)
        self.assertIn(urls[9], selected_10)  # 10.ª foto (fita métrica)
        self.assertEqual(len(selected_10), len(set(selected_10)))

        selected_8 = vd.select_audit_photo_urls(urls, max_photos=8)
        self.assertEqual(selected_8, urls[:4] + urls[-4:])
        self.assertIn(urls[8], selected_8)
        self.assertIn(urls[9], selected_8)
        self.assertEqual(len(selected_8), len(set(selected_8)))

        raw_bytes = [f"img_{i}".encode() for i in range(1, 11)]
        self.assertEqual(vd._pick_head_tail_bytes(raw_bytes, 8), raw_bytes[:4] + raw_bytes[-4:])

        watch = {"name": "Gant — Geral (Homem · L)", "market_ref_price": 55}
        item = {
            "vinted_id": "101",
            "title": "Camisola Gant algodão L",
            "brand": "Gant",
            "size": "L",
            "condition": "Muito bom",
            "price": 14.0,
            "url": "https://www.vinted.pt/items/101",
        }
        audit_8_10 = vd._format_audit(
            _valid_audit(),
            source="gemini",
            used_vision=True,
            photos_analyzed=8,
            photos_total=10,
            door_price=18.90,
            brand="Gant",
            title=item["title"],
            photo_count=8,
        )
        cap = vd._build_deal_caption(watch, item, audit_8_10, rank=1, total_sent=1, total_approved=1)
        self.assertIn("8/10 fotos", cap)

        audit_10_10 = vd._format_audit(
            _valid_audit(),
            source="gemini",
            used_vision=True,
            photos_analyzed=10,
            photos_total=10,
            door_price=18.90,
            brand="Gant",
            title=item["title"],
            photo_count=10,
        )
        cap_10 = vd._build_deal_caption(watch, item, audit_10_10, rank=1, total_sent=1, total_approved=1)
        self.assertIn("10/10 fotos", cap_10)

    def test_price_cap_25_20_rejected_for_jacket_and_pants(self):
        for title, cat, extra in (
            ("Casaco Gant acolchoado azul-marinho L", "outerwear", {"chest_cm": 59.0, "length_cm": 71.0}),
            ("Chinos Massimo Dutti bege 44", "pants", {"chest_cm": None, "length_cm": None, "shoulder_cm": None, "outseam_cm": 107.0, "waist_flat_cm": 44.0, "pants_label_size": "44", "pants_waist_w_equiv": 34}),
        ):
            brand = "Gant" if "Gant" in title else "Massimo Dutti"
            skip = vd.should_skip_before_ai(
                title=title,
                brand=brand,
                photo_count=6,
                door_price=25.20,
            )
            self.assertIsNotNone(skip, title)
            self.assertIn("24.00 €", skip)

            res = vd.apply_audit_gates(
                _valid_audit(category=cat, score=9, **extra),
                door_price=25.20,
                brand=brand,
                title=title,
                photo_count=6,
            )
            self.assertFalse(res["approved"])
            self.assertLessEqual(res["score"], 5)
            self.assertTrue(any("teto geral" in r for r in res["audit_gate_reasons"]))

    def test_price_caps_polo_and_uniqlo_before_ai(self):
        self.assertIsNotNone(
            vd.should_skip_before_ai(title="Polo Lacoste azul T5", brand="Lacoste", photo_count=5, door_price=20.50)
        )
        self.assertIsNotNone(
            vd.should_skip_before_ai(title="Camisola Uniqlo algodão L", brand="Uniqlo", photo_count=5, door_price=21.00)
        )
        self.assertIsNone(
            vd.should_skip_before_ai(title="Camisola Uniqlo algodão L", brand="Uniqlo", photo_count=5, door_price=19.50)
        )

    def test_ambiguous_size_with_spaces_rejected_in_title_size_desc(self):
        r1 = vd.should_skip_before_ai(
            title="Tommy Hilfiger sweater Size L / XL",
            brand="Tommy Hilfiger",
            photo_count=5,
            door_price=18.0,
        )
        self.assertIsNotNone(r1)
        self.assertIn("ambíguo", r1)

        r2 = vd.should_skip_before_ai(
            title="Camisola Gant azul",
            brand="Gant",
            photo_count=5,
            size="M - L",
            door_price=18.0,
        )
        self.assertIsNotNone(r2)

        r3 = vd.should_skip_before_ai(
            title="Camisola Gant azul L",
            brand="Gant",
            photo_count=5,
            description="Serve XL / XXL ou S / M.",
            door_price=18.0,
        )
        self.assertIsNotNone(r3)

    def test_polaire_fleece_pile_sweatpants_and_synthetic_pants_rejected(self):
        r_fleece = vd.should_skip_before_ai(
            title="Veste Polaire Uniqlo homme L Crazy Fleece",
            brand="Uniqlo",
            photo_count=6,
            door_price=18.0,
        )
        self.assertIsNotNone(r_fleece)
        self.assertIn("desportiva/sintética", r_fleece)

        r_sweatpants = vd.should_skip_before_ai(
            title="Lacoste Sweatpants homem L",
            brand="Lacoste",
            photo_count=6,
            door_price=19.0,
        )
        self.assertIsNotNone(r_sweatpants)

        for term in (
            "sweatpants", "jogging", "jogger", "trackpants", "tracksuit",
            "survêtement", "fato de treino", "calções", "shorts",
            "heattech", "polar", "polaire", "fleece", "pile",
        ):
            r = vd.should_skip_before_ai(
                title=f"Uniqlo {term} homem L",
                brand="Uniqlo",
                photo_count=5,
                door_price=15.0,
            )
            self.assertIsNotNone(r, f"Devia rejeitar {term!r}")

        res_poly = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                material_confirmed="100% poliéster",
                synthetic_pct=100,
                pants_label_size="44",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=108.0,
                waist_flat_cm=44.5,
            ),
            door_price=18.0,
            brand="Massimo Dutti",
            title="Calças Massimo Dutti azul-marinho 44",
            photo_count=5,
        )
        self.assertFalse(res_poly["approved"])
        self.assertTrue(any("sintéticos >= 30%" in r for r in res_poly["audit_gate_reasons"]))

    def test_sacoor_pants_42_rejected_and_44_new_without_measurements_capped_at_7(self):
        skip_42 = vd.should_skip_before_ai(
            title="Calças Sacoor Brothers tamanho 42 novas com etiquetas",
            brand="Sacoor Brothers",
            size="42",
            photo_count=6,
            door_price=20.0,
        )
        self.assertIsNotNone(skip_42)
        self.assertIn("42", skip_42)

        res_42_hallucinated = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=9,
                material_confirmed="98% algodão, 2% elastano",
                synthetic_pct=2,
                label_size_raw="42",
                pants_label_size="42",
                pants_waist_w_equiv=34,  # alucinação da IA
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=None,
                waist_flat_cm=None,
            ),
            door_price=20.0,
            brand="Sacoor Brothers",
            title="Calças Sacoor Brothers tamanho 42 novas com etiquetas",
            size="42",
            photo_count=6,
        )
        self.assertFalse(res_42_hallucinated["approved"])
        self.assertLessEqual(res_42_hallucinated["score"], 5)

        res_32 = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                material_confirmed="100% algodão",
                synthetic_pct=0,
                pants_label_size="42",
                pants_waist_w_equiv=32,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=107.0,
                waist_flat_cm=42.0,
            ),
            door_price=20.0,
            brand="Sacoor Brothers",
            title="Calças Sacoor Brothers azul",
            photo_count=6,
        )
        self.assertFalse(res_32["approved"])
        self.assertTrue(any("W32" in r for r in res_32["audit_gate_reasons"]))

        skip_44 = vd.should_skip_before_ai(
            title="Calças Sacoor Brothers tamanho 44 novas com etiquetas",
            brand="Sacoor Brothers",
            size="44",
            photo_count=6,
            door_price=20.0,
        )
        self.assertIsNone(skip_44)

        res_44_no_meas = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=9,
                material_confirmed="98% algodão, 2% elastano",
                synthetic_pct=2,
                label_size_raw="44",
                pants_label_size="44",
                pants_waist_w_equiv=34,
                has_measurements=False,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=None,
                waist_flat_cm=None,
            ),
            door_price=20.0,
            brand="Sacoor Brothers",
            title="Calças Sacoor Brothers tamanho 44 novas com etiquetas",
            size="44",
            photo_count=6,
        )
        self.assertTrue(res_44_no_meas["approved"])
        self.assertEqual(res_44_no_meas["score"], 7)
        self.assertIn("sem outseam", res_44_no_meas["score_cap_reasons"])
        self.assertIn("sem cintura plana", res_44_no_meas["score_cap_reasons"])

        res_44_no_waist = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=9,
                material_confirmed="98% algodão, 2% elastano",
                synthetic_pct=2,
                pants_label_size="44",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=108.0,
                waist_flat_cm=None,
            ),
            door_price=20.0,
            brand="Sacoor Brothers",
            title="Calças Sacoor Brothers 44",
            size="44",
            photo_count=6,
        )
        self.assertTrue(res_44_no_waist["approved"])
        self.assertEqual(res_44_no_waist["score"], 7)
        self.assertIn("sem cintura plana", res_44_no_waist["score_cap_reasons"])

    def test_pants_size_matrix_eu_inches_italian(self):
        for title, sz in (
            ("Chinos Massimo Dutti 40", "40"),
            ("Chinos Massimo Dutti 42", "42"),
            ("Chinos Massimo Dutti 48", "48"),
            ("Pantaloni Gant IT 48", "IT 48"),
            ("Pantaloni Gant IT 54", "IT 54"),
            ("Calças Gant W32 L32", "W32"),
            ("Calças Gant W33 L32", "W33"),
            ("Calças Gant W37 L32", "W37"),
            ("Calças Ralph Lauren 32/32", "32/32"),
        ):
            err = vd.should_skip_before_ai(title=title, size=sz, brand="Gant", photo_count=5, door_price=18.0)
            self.assertIsNotNone(err, f"Devia rejeitar {(title, sz)}")

        for title, sz in (
            ("Chinos Massimo Dutti 44", "44"),
            ("Chinos Massimo Dutti 46", "46"),
            ("Pantaloni Gant IT 50", "IT 50"),
            ("Pantaloni Gant IT 52", "IT 52"),
            ("Calças Gant W34 L32", "W34/L32"),
            ("Calças Gant W35 L34", "W35"),
            ("Calças Gant W36 L34", "W36"),
            ("Chinos Gant bege (42 cm cintura)", "44"),
        ):
            err = vd.should_skip_before_ai(title=title, size=sz, brand="Gant", photo_count=5, door_price=18.0)
            self.assertIsNone(err, f"Não devia rejeitar {(title, sz)}: {err}")

        self.assertIsNone(
            vd.should_skip_before_ai(
                title="Camisa de ganga Gant tamanho 42",
                brand="Gant",
                size="42",
                photo_count=5,
                door_price=19.0,
            )
        )

    def test_shirt_length_84_rejected(self):
        res_84 = vd.apply_audit_gates(
            _valid_audit(category="top", chest_cm=56.0, length_cm=84.0),
            door_price=19.0,
            brand="Ralph Lauren",
            title="Camisa Oxford Ralph Lauren azul L",
            photo_count=6,
        )
        self.assertFalse(res_84["approved"])
        self.assertTrue(any("69–80 cm" in r for r in res_84["audit_gate_reasons"]))

        res_68 = vd.apply_audit_gates(
            _valid_audit(category="top", chest_cm=56.0, length_cm=68.0),
            door_price=19.0,
            brand="Gant",
            title="Camisola Gant algodão L",
            photo_count=6,
        )
        self.assertFalse(res_68["approved"])

        res_80 = vd.apply_audit_gates(
            _valid_audit(category="top", chest_cm=56.0, length_cm=80.0),
            door_price=19.0,
            brand="Ralph Lauren",
            title="Camisa Oxford Ralph Lauren azul L",
            photo_count=6,
        )
        self.assertTrue(res_80["approved"])

    def test_old_years_2008_2013_defect_fade_and_unreadable_care_label(self):
        for yr in (2008, 2013):
            res_old = vd.apply_audit_gates(
                _valid_audit(production_year=yr, is_old_collection=False),
                door_price=16.0,
                brand="Tommy Hilfiger",
                title="Camisola Tommy Hilfiger algodão L",
                photo_count=6,
            )
            self.assertFalse(res_old["approved"])
            self.assertTrue(res_old["is_old_collection"])
            self.assertTrue(any(str(yr) in r for r in res_old["audit_gate_reasons"]))

        res_defect = vd.apply_audit_gates(
            _valid_audit(has_visible_defect_or_fade=True),
            door_price=16.0,
            brand="Gant",
            title="Sweatshirt Gant azul-marinho L",
            photo_count=6,
        )
        self.assertFalse(res_defect["approved"])
        self.assertTrue(any("defeito" in r for r in res_defect["audit_gate_reasons"]))

        res_nocare = vd.apply_audit_gates(
            _valid_audit(has_readable_care_label=False, material_confirmed="não legível"),
            door_price=13.50,
            brand="Massimo Dutti",
            title="Blazer Massimo Dutti azul L",
            photo_count=6,
        )
        self.assertFalse(res_nocare["approved"])
        self.assertTrue(any("composição" in r for r in res_nocare["audit_gate_reasons"]))

        res_womens = vd.apply_audit_gates(
            _valid_audit(category="outerwear", chest_cm=58.0, length_cm=70.0, is_womenswear_suspected=True),
            door_price=22.0,
            brand="Uniqlo",
            title="Blusão acolchoado Uniqlo L",
            photo_count=6,
        )
        self.assertFalse(res_womens["approved"])
        self.assertTrue(any("senhora" in r for r in res_womens["audit_gate_reasons"]))

    def test_existing_rules_and_prompt_clauses_preserved(self):
        self.assertIsNotNone(vd.should_skip_before_ai("Uniqlo UT KAWS sweatshirt L", brand="Uniqlo", door_price=15.0))
        self.assertIsNotNone(vd.should_skip_before_ai("Camisa Gant manga curta L", brand="Gant", door_price=15.0))
        self.assertIsNotNone(vd.should_skip_before_ai("Camisa Gant tamanho 43", brand="Gant", door_price=15.0))
        self.assertIsNotNone(vd.should_skip_before_ai("Pull Lacoste T6 azul", brand="Lacoste", door_price=15.0))
        self.assertIsNone(vd.should_skip_before_ai("Camisa Gant tamanho 42", brand="Gant", photo_count=5, door_price=20.0))
        self.assertIsNone(vd.should_skip_before_ai("Pull Lacoste T5 azul", brand="Lacoste", photo_count=5, door_price=22.0))

        for snippet in (
            "PT/ES/FR",
            "42 (ou <= 42) = W32",
            "IT 48",
            "IT 50 = W34",
            "8/08",
            "Crazy Fleece",
            "pants_label_size",
            "pants_waist_w_equiv",
            "waist_flat_cm",
            "ombros, cavas",
            "MESMO QUANDO A PEÇA É NOVA COM ETIQUETAS",
        ):
            self.assertIn(snippet, vd.AUDITOR_SYSTEM_PROMPT)


    def test_knit_tape_measure_short_length_65_rejected(self):
        # Cenário da fita métrica onde o tecido termina nos 65 cm (e o 70 vermelho está no fundo)
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                chest_cm=54.0,
                length_cm=65.0,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pull Tommy Hilfiger coton cachemire L",
            photo_count=9,
        )
        self.assertFalse(res["approved"])
        self.assertLessEqual(res["score"], 5)
        self.assertTrue(res["audit_gate_triggered"])
        self.assertTrue(any("69–80 cm" in r for r in res["audit_gate_reasons"]))

    def test_tommy_cotton_cashmere_and_url_old_collection_rejected(self):
        # Marcador Cotton Cashmere / www.tommy.com sem confirmação de production_year >= 2020
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                production_year=None,
                is_old_collection=True,
                chest_cm=55.0,
                length_cm=71.0,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pull Tommy Hilfiger Cotton Cashmere L",
            description="Etiqueta interior com www.tommy.com",
            photo_count=9,
        )
        self.assertFalse(res["approved"])
        self.assertLessEqual(res["score"], 5)
        self.assertTrue(res["is_old_collection"])
        self.assertTrue(any("coleção antiga" in r for r in res["audit_gate_reasons"]))

    def test_slim_pants_narrow_thigh_29_rejected(self):
        # Calças Slim W34/L34 com waist=45, outseam=105 e thigh=29 -> rejeitadas (< 31.0 cm)
        res = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=9,
                label_size_raw="W34/L34",
                pants_label_size="W34/L34",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=45.0,
                outseam_cm=105.0,
                thigh_flat_cm=29.0,
            ),
            door_price=21.0,
            brand="Gant",
            title="Calças Gant Slim W34/L34 bege",
            size="W34/L34",
            photo_count=6,
        )
        self.assertFalse(res["approved"])
        self.assertLessEqual(res["score"], 5)
        self.assertEqual(res["thigh_flat_cm"], 29.0)
        self.assertTrue(any("coxa demasiado estreita" in r for r in res["audit_gate_reasons"]))

    def test_slim_pants_missing_thigh_capped_at_7_with_fit_warning(self):
        # Calças Slim W34/L34 com waist=45, outseam=105 e thigh=None -> aprovadas com score <= 7 + aviso de coxa
        res = vd._format_audit(
            _valid_audit(
                category="pants",
                score=9,
                label_size_raw="W34/L34",
                pants_label_size="W34/L34",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=45.0,
                outseam_cm=105.0,
                thigh_flat_cm=None,
                fit_note="Cintura plana 45 cm e outseam 105 cm confirmados.",
            ),
            source="gemini",
            used_vision=True,
            photos_analyzed=6,
            photos_total=6,
            door_price=21.0,
            brand="Gant",
            title="Calças Gant Slim W34/L34 bege",
            default_item_type="pants",
            photo_count=6,
            size="W34/L34",
        )
        self.assertTrue(res["approved"])
        self.assertLessEqual(res["score"], 7)
        self.assertEqual(res["score"], 7)
        self.assertIn("sem largura da coxa (Slim)", res["score_cap_reasons"])
        self.assertIn("coxa", res["fit_note"].lower())
        self.assertIn("31 cm", res["fit_note"].lower())

        # Verifica cláusulas novas no SYSTEM_PROMPT
        for snippet in (
            "LEITURA RIGOROSA DE FITAS MÉTRICAS",
            "dezenas a vermelho",
            "bico de um decote em V",
            "Cotton Cashmere",
            "Pima Cotton",
            "www.tommy.com",
            "borboto/felpa excessiva",
            '"thigh_flat_cm": number | null',
            "largura plana da coxa logo abaixo do gancho (mínimo 31 cm)",
        ):
            self.assertIn(snippet, vd.AUDITOR_SYSTEM_PROMPT)

    def test_care_label_and_back_photo_soft_cap_under_20_and_strict_above_or_blazer_pants(self):
        # 1. Top limpo <= 15 € à porta sem etiqueta de composição -> aprovado com score=7 + aviso
        res_no_care = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                has_collar_label=True,
                has_readable_care_label=False,
                composition_text=None,
                material_confirmed="não visível",
                chest_cm=54.0,
                length_cm=70.0,
                fit_note="Medidas confirmadas (54x70 cm).",
            ),
            door_price=14.50,
            brand="Tommy Hilfiger",
            title="Pull Tommy Hilfiger ras-de-cou L",
            photo_count=8,
        )
        self.assertTrue(res_no_care["approved"])
        self.assertEqual(res_no_care["score"], 7)
        self.assertIn("etiqueta composição ilegível/ausente", res_no_care["score_cap_reasons"])
        self.assertIn("etiqueta interior de composição/código", res_no_care["fit_note"].lower())

        # 2. Top limpo <= 20 € à porta sem foto completa das costas -> bloqueio rígido (rejeitado)
        res_no_back = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                has_full_back=False,
                chest_cm=55.0,
                length_cm=72.0,
                fit_note="Medidas confirmadas.",
            ),
            door_price=18.90,
            brand="Gant",
            title="Camisola Gant algodão L",
            photo_count=5,
        )
        self.assertFalse(res_no_back["approved"])
        self.assertLessEqual(res_no_back["score"], 5)
        self.assertTrue(any("costas" in r.lower() for r in res_no_back["audit_gate_reasons"]))

        # 3. Top > 20 € à porta sem etiqueta de composição -> REJEITADO
        res_over_20 = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                has_readable_care_label=False,
                material_confirmed="não visível",
                chest_cm=55.0,
                length_cm=72.0,
            ),
            door_price=21.50,
            brand="Gant",
            title="Camisola Gant algodão L",
            photo_count=6,
        )
        self.assertFalse(res_over_20["approved"])
        self.assertLessEqual(res_over_20["score"], 5)
        self.assertTrue(any("composição" in r for r in res_over_20["audit_gate_reasons"]))

        # 4. Calças <= 20 € à porta sem etiqueta de composição -> REJEITADAS (risco de poliéster)
        res_pants_no_care = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                has_readable_care_label=False,
                material_confirmed="não visível",
                pants_label_size="44",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=44.5,
                outseam_cm=106.0,
                thigh_flat_cm=32.0,
            ),
            door_price=18.00,
            brand="Massimo Dutti",
            title="Chinos Massimo Dutti bege 44",
            size="44",
            photo_count=6,
        )
        self.assertFalse(res_pants_no_care["approved"])
        self.assertTrue(any("composição" in r for r in res_pants_no_care["audit_gate_reasons"]))

        # 5. Blazer <= 20 € à porta sem foto das costas -> REJEITADO
        res_blazer_no_back = vd.apply_audit_gates(
            _valid_audit(
                category="outerwear",
                score=8,
                has_full_back=False,
                chest_cm=58.0,
                length_cm=72.0,
            ),
            door_price=16.00,
            brand="Sacoor Brothers",
            title="Blazer Sacoor Brothers azul L",
            photo_count=5,
        )
        self.assertFalse(res_blazer_no_back["approved"])
        self.assertTrue(any("costas" in r for r in res_blazer_no_back["audit_gate_reasons"]))

        # 6. Frente incompleta continua a ser rejeição fatal mesmo <= 20 €
        res_no_front = vd.apply_audit_gates(
            _valid_audit(category="top", score=8, has_full_front=False),
            door_price=14.00,
            brand="Gant",
            title="Camisola Gant azul L",
            photo_count=5,
        )
        self.assertFalse(res_no_front["approved"])
        self.assertTrue(any("frente" in r for r in res_no_front["audit_gate_reasons"]))

    def test_global_round_robin_audit_queue_uses_all_18_audits_up_to_4_per_watch(self):
        # 9 marcas: 4 vazias + 5 com 5 candidatos cada (inclui 1 skip pré-IA na marca 0)
        queues = []
        for w in range(9):
            cands = []
            if w in (0, 2, 4, 6, 8):
                for j in range(5):
                    cands.append({"vinted_id": f"{w}_{j}", "skip": (w == 0 and j == 0)})
            queues.append({"watch": {"id": f"w{w}", "name": f"Watch {w}"}, "candidates": cands})

        audited_order = []
        per_watch_counts = {}

        def _eval(watch, item):
            if item.get("skip"):
                return False
            audited_order.append((watch["id"], item["vinted_id"]))
            per_watch_counts[watch["id"]] = per_watch_counts.get(watch["id"], 0) + 1
            return True

        used = vd.drain_round_robin_audit_queues(queues, _eval, max_per_watch=4, max_global=18)
        self.assertEqual(used, 18)
        self.assertEqual(per_watch_counts, {"w0": 4, "w2": 4, "w4": 4, "w6": 3, "w8": 3})
        # Primeira ronda audita 1 de cada marca ativa antes de passar à 2.ª ronda
        self.assertEqual([w for w, _ in audited_order[:5]], ["w0", "w2", "w4", "w6", "w8"])
        # Skip pré-IA em w0_0 não fez w0 perder a sua vez na 1.ª ronda
        self.assertEqual(audited_order[0], ("w0", "0_1"))

        # 9 marcas todas com 4 candidatos -> 2 por marca = 18 (nenhuma marca fica a 0)
        full_queues = [
            {"watch": {"id": f"m{w}"}, "candidates": [{"vinted_id": f"{w}_{j}"} for j in range(4)]}
            for w in range(9)
        ]
        counts_full = {}
        used_full = vd.drain_round_robin_audit_queues(
            full_queues,
            lambda w, it: counts_full.__setitem__(w["id"], counts_full.get(w["id"], 0) + 1) or True,
            max_per_watch=4,
            max_global=18,
        )
        self.assertEqual(used_full, 18)
        self.assertTrue(all(v == 2 for v in counts_full.values()))
        self.assertEqual(len(counts_full), 9)

    def test_french_col_en_v_blocked_by_global_blacklist(self):
        watch = {
            "id": "th",
            "name": "Tommy Hilfiger",
            "max_landed_price": 24.0,
            "market_ref_price": 52.0,
            "allowed_sizes": ["L"],
            "min_condition": "Muito bom",
        }
        item = {
            "vinted_id": "999",
            "title": "Pull Tommy Hilfiger coton cachemire col en V noir Homme taille L",
            "description": "",
            "brand": "Tommy Hilfiger",
            "size": "L",
            "condition": "Muito bom",
            "price": 15.0,
            "url": "https://www.vinted.pt/items/999",
        }
        ok, reason = vd.passes_deterministic_filters(watch, item)
        self.assertFalse(ok)
        self.assertIn("col en v", reason)

    def test_step1_evidence_first_schema_order_and_adaptive_1280px_encoding(self):
        for prompt_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Gant", category="pants", stage=2),
        ):
            idx_care = prompt_txt.index('"care_label_literal"')
            idx_tape = prompt_txt.index('"tape_reading_evidence"')
            idx_def = prompt_txt.index('"defect_check"')
            idx_age = prompt_txt.index('"age_markers_found"')
            idx_score = prompt_txt.rindex('"score"')
            idx_app = prompt_txt.rindex('"approved"')
            self.assertLess(idx_care, idx_score)
            self.assertLess(idx_tape, idx_score)
            self.assertLess(idx_def, idx_score)
            self.assertLess(idx_age, idx_score)
            self.assertLess(idx_score, idx_app)

        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (2000, 1500), color=(30, 50, 90)).save(buf, format="JPEG", quality=95)
        raw_bytes = buf.getvalue()

        low_b = vd.encode_jpeg_bytes(raw_bytes, max_dim=768, quality=80)
        hi_b = vd.encode_jpeg_bytes(raw_bytes, max_dim=1280, quality=88)
        with Image.open(io.BytesIO(low_b)) as im_low, Image.open(io.BytesIO(hi_b)) as im_hi:
            self.assertEqual(max(im_low.size), 768)
            self.assertEqual(max(im_hi.size), 1280)

        item = {"photo_urls": ["https://images1.vinted.net/t/item/f1024/a.jpg"]}
        hi_list = vd.build_stage2_highres_photos(
            item,
            raw_cache_by_url={"https://images1.vinted.net/t/item/f1024/a.jpg": raw_bytes},
            fallback_photos=[low_b],
        )
        self.assertEqual(len(hi_list), 1)
        with Image.open(io.BytesIO(hi_list[0])) as im_s2:
            self.assertEqual(max(im_s2.size), vd.STAGE2_IMAGE_MAX_DIM)

    def test_step1_and_2_two_stage_funnel_adversarial_rejection_confirmation_and_fallback(self):
        import json
        from unittest import mock

        watch = {"id": "th", "name": "Tommy Hilfiger — Geral (Homem · L)", "market_ref_price": 52.0}
        item = {
            "vinted_id": "55501",
            "title": "Pull Tommy Hilfiger coton L",
            "brand": "Tommy Hilfiger",
            "size": "L",
            "condition": "Muito bom",
            "price": 15.0,
            "description": "",
            "url": "https://www.vinted.pt/items/55501",
            "photo_urls": ["https://images1.vinted.net/t/a.jpg"] * 5,
            "total_photos_found": 5,
        }
        photos = [b"fake_jpg"] * 5

        s1_reject_json = json.dumps(_valid_audit(approved=False, score=4, has_visible_defect_or_fade=True))
        pipe_a = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_reject_json, True, 5)),              mock.patch.object(vd, "run_stage2_verification") as m_s2:
            out_a = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_a)
            self.assertFalse(out_a["approved"])
            self.assertEqual(out_a["stage2_status"], "skipped_rejected")
            m_s2.assert_not_called()

        s1_ok_json = json.dumps(_valid_audit(approved=True, score=9, chest_cm=54.0, length_cm=70.0))
        s2_refuted = vd._format_audit(
            _valid_audit(approved=False, score=4, chest_cm=54.0, length_cm=65.0, tape_reading_evidence="Tecido termina nos 65 cm"),
            source="gemini-3.8-flash",
            used_vision=True,
            photos_analyzed=5,
            door_price=19.95,
            brand="Tommy Hilfiger",
            title=item["title"],
            photo_count=5,
        )
        s2_refuted["stage2_model"] = "gemini-3.8-flash"
        pipe_b = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "run_stage2_verification", return_value=s2_refuted) as m_s2:
            out_b = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_b)
            self.assertFalse(out_b["approved"])
            self.assertLessEqual(out_b["score"], 5)
            self.assertEqual(out_b["stage2_status"], "rejected")
            self.assertEqual(out_b["stage2_model"], "gemini-3.8-flash")
            m_s2.assert_called_once()

        s2_confirmed = vd._format_audit(
            _valid_audit(approved=True, score=8, chest_cm=54.0, length_cm=71.0),
            source="gemini-3.8-flash",
            used_vision=True,
            photos_analyzed=5,
            door_price=19.95,
            brand="Tommy Hilfiger",
            title=item["title"],
            photo_count=5,
        )
        s2_confirmed["stage2_model"] = "gemini-3.8-flash"
        pipe_c = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "run_stage2_verification", return_value=s2_confirmed):
            out_c = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_c)
            self.assertTrue(out_c["approved"])
            self.assertEqual(out_c["score"], 8)
            self.assertEqual(out_c["stage2_status"], "confirmed")
            cap_c = vd._build_deal_caption(watch, item, out_c, rank=1, total_sent=1, total_approved=1)
            self.assertIn("✓ gemini-3.8-flash", cap_c)

        pipe_d = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "run_stage2_verification", return_value=None):
            out_d = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_d)
            self.assertTrue(out_d["approved"])
            self.assertEqual(out_d["score"], 7)
            self.assertEqual(out_d["stage2_status"], "unavailable")

    def test_step2_shared_core_filters_json_vision_pool_and_modular_prompts(self):
        import ai_auditor_core as core

        cfg = vd.build_vinted_ai_config()
        self.assertEqual(cfg["stage1_models"][0], "gemini-3.1-flash-lite")
        self.assertIn("gemini-3.5-flash-lite", cfg["stage1_models"])
        self.assertIn("gemini-3.8-flash", cfg["priority_verifiers"])
        self.assertEqual(cfg["gemini_timeout_seconds"], 65)
        self.assertEqual(cfg["requesty_timeout_seconds"], 70)
        self.assertEqual(cfg["openrouter_timeout_seconds"], 45)
        self.assertEqual(cfg["external_vision_models"], ["requesty:google/gemma-4-31b-it"])

        client = core.MultiProviderAIClient(
            config=cfg,
            api_keys={
                "gemini": "gem_k",
                "groq": "grq_k",
                "sambanova": "smb_k",
                "nvidia": "nv_k",
                "openrouter": "or_k",
                "requesty": "req_k",
            },
        )
        vis_pool = client.build_verifier_pool(require_vision=True)
        self.assertIn("gemini-3.8-flash", vis_pool)
        self.assertIn("requesty:google/gemma-4-31b-it", vis_pool)
        self.assertIn("gemini-3.1-flash-lite", vis_pool)
        self.assertLess(vis_pool.index("gemini-3.6-flash"), vis_pool.index("requesty:google/gemma-4-31b-it"))
        self.assertLess(vis_pool.index("requesty:google/gemma-4-31b-it"), vis_pool.index("gemini-3.1-flash-lite"))
        self.assertLess(vis_pool.index("gemini-3.1-flash-lite"), vis_pool.index("openrouter:openrouter/free"))
        self.assertNotIn("sambanova:gemma-4-31B-it", vis_pool)
        self.assertNotIn("nvidia:nvidia/nemotron-3.5-super-vl-120b-a12b", vis_pool)
        self.assertNotIn("gemma-4-31b-it", vis_pool)
        self.assertNotIn("groq:openai/gpt-oss-120b", vis_pool)
        self.assertNotIn("groq:qwen/qwen3.8-27b", vis_pool)

        p_tommy = core.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1)
        self.assertIn("TOMMY HILFIGER", p_tommy)
        self.assertIn("www.tommy.com", p_tommy)
        self.assertNotIn("MASSIMO DUTTI", p_tommy)
        self.assertNotIn("IT 50 = W34", p_tommy)

        p_gant_pants = core.build_vinted_system_prompt(brand="Gant", category="pants", stage=2)
        self.assertIn("GANT", p_gant_pants)
        self.assertIn("thigh_flat_cm", p_gant_pants)
        self.assertIn("ADVOGADO DO DIABO", p_gant_pants)
        self.assertNotIn("Camisas por colarinho", p_gant_pants)

        p_deals = core.build_deal_monitor_system_prompt(
            channel_name="Chollometro",
            category_hint="Eletrónica",
            filters_cfg={"channels": [{"name": "Chollometro", "exclude_keywords": ["usado"]}]},
            stage=2,
        )
        self.assertIn("Chollometro", p_deals)
        self.assertIn("35%", p_deals)
        self.assertIn("product_exact_model", p_deals)
        self.assertLess(p_deals.index('"hidden_conditions"'), p_deals.index('"approved"'))

    def test_step3_feedback_store_callbacks_and_slash_feedback_non_destructive(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpd:
            fb_path = Path(tmpd) / "fb.json"
            store = vd.FeedbackStore(fb_path)
            store.register_alert(
                "77701",
                {
                    "brand": "Tommy Hilfiger",
                    "category": "top",
                    "title": "Pull Tommy L",
                    "door_price": 19.95,
                    "score": 8,
                    "stage1_model": "gemini-3.5-flash-lite",
                    "stage2_model": "gemini-3.8-flash",
                    "stage2_status": "confirmed",
                },
            )
            store.register_alert(
                "77702",
                {
                    "brand": "Gant",
                    "category": "pants",
                    "title": "Chinos Gant Slim W34",
                    "door_price": 21.0,
                    "score": 7,
                    "stage1_model": "gemini-3.5-flash-lite",
                    "stage2_model": "gemini-3.8-flash",
                    "stage2_status": "confirmed",
                },
            )

            seen = {}
            fake_updates = [
                {
                    "update_id": 100,
                    "callback_query": {
                        "id": "cq_other",
                        "from": {"id": 12345},
                        "data": "sold:42",
                        "message": {"chat": {"id": 12345}, "message_id": 10},
                    },
                },
                {
                    "update_id": 101,
                    "callback_query": {
                        "id": "cq_1",
                        "from": {"id": 12345},
                        "data": "vdfb:good:ok:77701",
                        "message": {"chat": {"id": 12345}, "message_id": 11, "text": "Avaliar achado #77701"},
                    },
                },
                {
                    "update_id": 102,
                    "callback_query": {
                        "id": "cq_2",
                        "from": {"id": 12345},
                        "data": "vdfb:fp:meas:77702",
                        "message": {"chat": {"id": 12345}, "message_id": 12, "text": "Avaliar achado #77702"},
                    },
                },
                {
                    "update_id": 103,
                    "message": {
                        "chat": {"id": 12345},
                        "text": "/feedback",
                    },
                },
            ]

            sent_texts = []
            with mock.patch.object(vd, "tg_post", return_value=fake_updates),                  mock.patch.object(vd, "send_text_message", side_effect=lambda txt, **kw: sent_texts.append(txt)):
                count = vd.process_telegram_log_commands(seen, feedback_store=store)

            self.assertEqual(count, 3)
            self.assertNotIn(100, seen["_meta"]["handled_log_update_ids"])
            self.assertIn(101, seen["_meta"]["handled_log_update_ids"])
            self.assertIn(102, seen["_meta"]["handled_log_update_ids"])
            self.assertIn(103, seen["_meta"]["handled_log_update_ids"])

            metrics = store.get_metrics()
            self.assertEqual(metrics["total"], 2)
            self.assertEqual(metrics["good"], 1)
            self.assertEqual(metrics["fp"], 1)
            self.assertEqual(metrics["precision_pct"], 50.0)
            self.assertEqual(metrics["fp_reasons"], {"meas": 1})
            self.assertTrue(sent_texts and "50.0%" in sent_texts[0])

            store.save()
            reloaded = vd.FeedbackStore(fb_path)
            golden = reloaded.export_golden_cases()
            self.assertEqual(len(golden), 2)
            self.assertTrue(any(g["item_id"] == "77702" and not g["expected_approved"] for g in golden))

    def test_uniqlo_care_label_code_211_womens_rejected_and_logged(self):
        with self.assertLogs(vd.log, level="INFO") as cm:
            res = vd.apply_audit_gates(
                _valid_audit(
                    category="outerwear",
                    score=8,
                    material_confirmed="90% penugem, 10% penas",
                    care_label_code="211-411234",
                    chest_cm=58.0,
                    length_cm=70.0,
                    is_womenswear_suspected=False,
                    is_old_collection=False,
                ),
                door_price=22.50,
                brand="Uniqlo",
                title="Casaco Uniqlo Ultra Light Down L",
                default_item_type="outerwear",
                photo_count=8,
            )
        self.assertFalse(res["approved"])
        self.assertTrue(res["is_womenswear_suspected"])
        self.assertEqual(res["care_label_code"], "211-411234")
        self.assertTrue(
            any(
                "Possível peça de senhora pela codificação da etiqueta Uniqlo (care_label_code=211-411234)" in r
                for r in res["audit_gate_reasons"]
            )
        )
        self.assertTrue(any("211-411234" in line for line in cm.output))

    def test_uniqlo_care_label_code_01_21_womens_rejected(self):
        res = vd.apply_audit_gates(
            _valid_audit(
                category="outerwear",
                score=8,
                material_confirmed="90% penugem, 10% penas",
                care_label_code="01-21-8F001A",
                chest_cm=58.0,
                length_cm=70.0,
                is_womenswear_suspected=False,
                is_old_collection=False,
            ),
            door_price=22.50,
            brand="Uniqlo",
            title="Casaco Uniqlo Ultra Light Down L",
            default_item_type="outerwear",
            photo_count=8,
        )
        self.assertFalse(res["approved"])
        self.assertTrue(res["is_womenswear_suspected"])
        self.assertEqual(res["care_label_code"], "01-21-8F001A")
        self.assertTrue(
            any("care_label_code=01-21-8F001A" in r for r in res["audit_gate_reasons"])
        )

    def test_uniqlo_care_label_code_311_mens_matte_valid_measurements_approved(self):
        res = vd.apply_audit_gates(
            _valid_audit(
                category="outerwear",
                score=8,
                material_confirmed="90% penugem, 10% penas",
                care_label_code="311-450123",
                chest_cm=59.0,
                length_cm=70.0,
                is_womenswear_suspected=False,
                is_old_collection=False,
            ),
            door_price=22.50,
            brand="Uniqlo",
            title="Casaco Uniqlo Ultra Light Down mate L",
            default_item_type="outerwear",
            photo_count=8,
        )
        self.assertTrue(res["approved"])
        self.assertFalse(res["is_womenswear_suspected"])
        self.assertEqual(res["care_label_code"], "311-450123")
        self.assertFalse(res["audit_gate_triggered"])

    def test_uniqlo_unreadable_care_label_code_but_womenswear_silhouette_rejected(self):
        res = vd.apply_audit_gates(
            _valid_audit(
                category="outerwear",
                score=8,
                material_confirmed="90% penugem, 10% penas",
                care_label_code=None,
                chest_cm=58.0,
                length_cm=70.0,
                is_womenswear_suspected=True,
                is_old_collection=False,
            ),
            door_price=19.50,
            brand="Uniqlo",
            title="Casaco Uniqlo Ultra Light Down L",
            default_item_type="outerwear",
            photo_count=7,
        )
        self.assertFalse(res["approved"])
        self.assertTrue(res["is_womenswear_suspected"])
        self.assertIsNone(res["care_label_code"])
        self.assertTrue(any("senhora" in r.lower() for r in res["audit_gate_reasons"]))

    def test_uniqlo_ultra_light_down_shiny_bronze_old_collection_rejected(self):
        res = vd.apply_audit_gates(
            _valid_audit(
                category="outerwear",
                score=8,
                material_confirmed="90% penugem, 10% penas",
                care_label_code="311-429001",
                chest_cm=59.0,
                length_cm=70.0,
                is_womenswear_suspected=False,
                is_old_collection=True,
            ),
            door_price=21.00,
            brand="Uniqlo",
            title="Casaco Uniqlo Ultra Light Down bronze L",
            default_item_type="outerwear",
            photo_count=8,
        )
        self.assertFalse(res["approved"])
        self.assertTrue(res["is_old_collection"])
        self.assertTrue(any("coleção antiga" in r.lower() for r in res["audit_gate_reasons"]))

        # Verifica também que ambos os prompts (monolítico e modular Uniqlo) incluem as novas cláusulas e schema
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Uniqlo", title="Casaco Ultra Light Down", category="outerwear", stage=1),
            vd.build_vinted_system_prompt(brand="Uniqlo", title="Casaco Ultra Light Down", category="outerwear", stage=2),
        ):
            self.assertIn('"care_label_code"', p_txt)
            self.assertIn("2xx-", p_txt)
            self.assertIn("0x-2x-", p_txt)
            self.assertIn("gomos horizontais estreitos", p_txt)
            self.assertIn("efeito espelhado", p_txt)
            self.assertLess(p_txt.index('"care_label_code"'), p_txt.rindex('"score"'))

    def test_bare_polo_ralph_lauren_and_lacoste_t44_blocked_before_ai_and_missing_meas_prompt_guidance(self):
        # 1. Títulos "Polo Ralph Lauren ..." sem outra categoria de peça devem ser filtrados antes da IA
        watch_rl = {
            "id": "rl",
            "name": "Ralph Lauren — Geral (Homem · L)",
            "max_landed_price": 24.0,
            "market_ref_price": 55.0,
            "allowed_sizes": ["L"],
            "min_condition": "Muito bom",
        }
        for polo_title in (
            "Polo Ralph Lauren homme",
            "Polo Ralph Lauren Blanc Homme Taille L",
            "Polo Ralph lauren Blu",
        ):
            ok, reason = vd.passes_deterministic_filters(
                watch_rl,
                {
                    "vinted_id": "1",
                    "title": polo_title,
                    "description": "",
                    "brand": "Ralph Lauren",
                    "size": "L",
                    "condition": "Muito bom",
                    "price": 15.0,
                    "url": "https://www.vinted.pt/items/1",
                },
            )
            self.assertFalse(ok, f"Devia bloquear polo RL: {polo_title!r}")
            self.assertIn("polo", reason.lower())

        # Mas peças não-polo da marca "Polo Ralph Lauren" continuam a passar
        for non_polo_title, desc in (
            ("Camisa Polo Ralph Lauren azul L", ""),
            ("Pull Polo Ralph Lauren algodão L", ""),
            ("Polo Ralph Lauren azul L", "Camisola de algodão em ótimo estado"),
            ("Chemise Ralph Lauren", ""),
        ):
            ok, reason = vd.passes_deterministic_filters(
                watch_rl,
                {
                    "vinted_id": "2",
                    "title": non_polo_title,
                    "description": desc,
                    "brand": "Ralph Lauren",
                    "size": "L",
                    "condition": "Muito bom",
                    "price": 15.0,
                    "url": "https://www.vinted.pt/items/2",
                },
            )
            self.assertTrue(ok, f"Não devia bloquear {non_polo_title!r}: {reason}")

        # 2. Chemise Lacoste T44 bloqueada no pré-filtro (poupa chamada à IA)
        skip_t44 = vd.should_skip_before_ai(
            title="Chemise Lacoste T44",
            brand="Lacoste",
            photo_count=6,
            door_price=16.80,
        )
        self.assertIsNotNone(skip_t44)

        # 3. Prompts (monolítico + Fase 1 + Fase 2) deixam explícito que ausência de medidas NÃO é rejeição
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Mike Davis", category="top", stage=1),
        ):
            self.assertIn("AUSÊNCIA DE MEDIDAS NÃO É MOTIVO DE REJEIÇÃO", p_txt)
            self.assertIn("APROVA com `approved = true` e `score = 7`", p_txt)
        p_s2 = vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=2)
        self.assertIn("NÃO refutes uma peça limpa apenas por ausência de medidas", p_s2)

    def test_care_label_tommy_quarter_zip_19_95_collar_only_rejected(self):
        # 1. Quarter-zip Tommy Hilfiger a 19.95 € à porta com collar_label=True, care_label=False, composition_text=None
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_collar_label=True,
                has_readable_care_label=False,
                composition_text=None,
                material_confirmed="não visível",
                chest_cm=55.0,
                length_cm=71.0,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pull quarter-zip Tommy Hilfiger L",
            photo_count=7,
        )
        self.assertFalse(res["approved"])
        self.assertTrue(res["has_collar_label"])
        self.assertFalse(res["has_readable_care_label"])
        self.assertIsNone(res["composition_text"])
        self.assertTrue(
            any(
                "Sem etiqueta interior de composição legível acima de 15,00 € à porta (preco_a_porta=19.95 €)" in r
                for r in res["audit_gate_reasons"]
            )
        )

    def test_care_label_gant_sweatshirt_19_95_contradictory_text_forces_false_and_rejects(self):
        # 2. Sweatshirt Gant a 19.95 € onde a IA devolve has_readable_care_label=True e composition_text="100% algodão",
        #    mas resumo ou ação mencionam ausência/pedido de foto da etiqueta de composição
        for field_overrides in (
            {
                "verdict": "Sweatshirt Gant L em bom estado.",
                "fit_note": "Confirmar medidas; pede ao vendedor foto da etiqueta interior de composição.",
            },
            {
                "verdict": "Sweatshirt Gant L limpa, mas falta foto legível da etiqueta de composição.",
                "fit_note": "Pedir axila a axila e comprimento nas costas.",
            },
            {
                "summary": "Sweatshirt Gant L limpa.",
                "action_measures": "Pedir foto da etiqueta de composição ao vendedor.",
            },
        ):
            res = vd.apply_audit_gates(
                _valid_audit(
                    category="top",
                    score=8,
                    has_collar_label=True,
                    has_readable_care_label=True,
                    composition_text="100% algodão",
                    material_confirmed="100% algodão",
                    **field_overrides,
                ),
                door_price=19.95,
                brand="Gant",
                title="Sweatshirt Gant azul-marinho L",
                photo_count=6,
            )
            self.assertFalse(res["has_readable_care_label"], field_overrides)
            self.assertFalse(res["approved"], field_overrides)
            self.assertTrue(
                any("acima de 15,00 € à porta (preco_a_porta=19.95 €)" in r for r in res["audit_gate_reasons"]),
                field_overrides,
            )

    def test_care_label_19_95_missing_or_no_pct_composition_text_forces_false_and_rejects(self):
        # 3. Peça a 19.95 € com has_readable_care_label=True mas composition_text=None ou sem '%'
        for bad_comp in (None, "", "algodão", "cotton", "não legível"):
            res = vd.apply_audit_gates(
                _valid_audit(
                    category="top",
                    score=8,
                    has_collar_label=True,
                    has_readable_care_label=True,
                    composition_text=bad_comp,
                    material_confirmed="100% algodão",
                ),
                door_price=19.95,
                brand="Gant",
                title="Sweatshirt Gant L",
                photo_count=6,
            )
            self.assertFalse(res["has_readable_care_label"], f"bad_comp={bad_comp!r}")
            self.assertFalse(res["approved"], f"bad_comp={bad_comp!r}")
            self.assertTrue(
                any("acima de 15,00 € à porta (preco_a_porta=19.95 €)" in r for r in res["audit_gate_reasons"]),
                f"bad_comp={bad_comp!r}",
            )

    def test_care_label_14_50_missing_caps_score_at_7_and_rejects_in_strict_mode(self):
        # 4. Peça a 14.50 € à porta com has_readable_care_label=False -> score <= 7 + pedido de foto (ou approved=False em modo estrito)
        res_soft = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                has_collar_label=True,
                has_readable_care_label=False,
                composition_text=None,
                material_confirmed="não visível",
                fit_note="Medidas confirmadas (56x73 cm).",
            ),
            door_price=14.50,
            brand="Gant",
            title="Sweatshirt Gant L",
            photo_count=6,
            strict_care_label_under_15=False,
        )
        self.assertTrue(res_soft["approved"])
        self.assertLessEqual(res_soft["score"], 7)
        self.assertEqual(res_soft["score"], 7)
        self.assertIn("etiqueta interior de composição/código", res_soft["fit_note"].lower())

        res_strict = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=9,
                has_collar_label=True,
                has_readable_care_label=False,
                composition_text=None,
                material_confirmed="não visível",
            ),
            door_price=14.50,
            brand="Gant",
            title="Sweatshirt Gant L",
            photo_count=6,
            strict_care_label_under_15=True,
        )
        self.assertFalse(res_strict["approved"])
        self.assertLessEqual(res_strict["score"], 5)

    def test_care_label_19_95_valid_composition_and_clean_text_approved_and_prompts_updated(self):
        # 5. Peça válida a 19.95 € com has_readable_care_label=True, composition_text="100% algodão" e texto limpo
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_collar_label=True,
                has_readable_care_label=True,
                composition_text="100% algodão",
                material_confirmed="100% algodão",
                verdict="100% algodão confirmado na etiqueta interior de cuidados, tamanho L nítido e sem defeitos.",
                fit_note="Medidas confirmadas (56 cm peito, 73 cm comprimento).",
            ),
            door_price=19.95,
            brand="Gant",
            title="Sweatshirt Gant azul-marinho L",
            photo_count=6,
        )
        self.assertTrue(res["approved"])
        self.assertTrue(res["has_readable_care_label"])
        self.assertEqual(res["composition_text"], "100% algodão")
        self.assertFalse(res["audit_gate_triggered"])

        # Verifica atualização dos prompts (monolítico + modular Fase 1 e Fase 2)
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Gant", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=2),
        ):
            self.assertIn('"has_collar_label"', p_txt)
            self.assertIn('"composition_text"', p_txt)
            self.assertIn("collar_label", p_txt)
            self.assertIn("15,00 €", p_txt)
            self.assertLess(p_txt.index('"composition_text"'), p_txt.rindex('"score"'))
            self.assertLess(p_txt.index('"has_collar_label"'), p_txt.rindex('"score"'))

    def test_pre_ai_multilang_vneck_underwear_socks_swim_hats_lots_kids_subbrands(self):
        # 1. Todos os padrões de ruído observados no log real de 27/12 devem ser barrados a 0 €
        blocked_cases = [
            ("Jersey punto cuello en V GANT negro– Talla L", "Gant", ""),
            ("Blauwe trui katoen met v hals maat L Tommy", "Tommy Hilfiger", ""),
            ('Maglioncino Con Collo A “ V “ Rosso Zod', "Lacoste", ""),
            ("Maglione Lacoste scollo a V", "Lacoste", ""),
            ("Boxer Polo Ralph Lauren", "Ralph Lauren", ""),
            ("Slip Lacoste neuf taille M", "Lacoste", ""),
            ("Chaussettes courtes lacoste noir neuve", "Lacoste", ""),
            ("Lacoste bañador original hombre", "Lacoste", ""),
            ("Maillot short de bain tommy Hilfiger bleu", "Tommy Hilfiger", ""),
            ("Bob Tommy Hilfiger", "Tommy Hilfiger", ""),
            ("Lot 2 chemises Massimo Dutti taille L", "Massimo Dutti", ""),
            ("Lot de 2 pulls Tommy Hilfiger L", "Tommy Hilfiger", ""),
            ("Conjunto 4 camisas L Mike Davis, Sacoor", "Mike Davis", ""),
            ("Lote tres camisas de Massimo Dutti. Talla L", "Massimo Dutti", ""),
            ("Lote de camisas de Massimo Dutti. Talla L", "Massimo Dutti", ""),
            ("pollo lacoste vert taille enfant", "Lacoste", ""),
            ("Felpa GANT Sportswear con cappuccio giallo", "Gant", ""),
            ("Sudadera gant use Sport azul marino logo", "Gant", ""),
        ]
        for title, brand, desc in blocked_cases:
            skip = vd.should_skip_before_ai(
                title=title,
                brand=brand,
                description=desc,
                photo_count=6,
                door_price=16.80,
            )
            is_polo = vd._is_polo_listing(title, desc)
            self.assertTrue(
                bool(skip) or is_polo,
                f"Devia bloquear antes da IA: {title!r} (skip={skip!r}, is_polo={is_polo})",
            )

        # 2. Peças legítimas não podem sofrer falsos bloqueios (ex.: "a lot of" na descrição)
        for ok_title, ok_brand, ok_desc in (
            ("Sweatshirt Gant azul-marinho L", "Gant", "In great condition with a lot of life left."),
            ("Pull Tommy Hilfiger coton cachemire L", "Tommy Hilfiger", "100% algodão/caxemira, tamanho L"),
            ("Camisa Sacoor Brothers azul L", "Sacoor Brothers", "Regular fit, usado uma vez"),
        ):
            self.assertIsNone(
                vd.should_skip_before_ai(
                    title=ok_title,
                    brand=ok_brand,
                    description=ok_desc,
                    photo_count=6,
                    door_price=19.95,
                ),
                f"Falso bloqueio em {ok_title!r}",
            )

    def test_daily_file_logger_captures_ai_auditor_core_warnings_and_filters_json_verifier_order(self):
        import logging
        import tempfile
        from pathlib import Path
        import ai_auditor_core as core

        # 1. FileHandler diário deve capturar avisos emitidos pelo logger ai_auditor_core (Fase 2)
        with tempfile.TemporaryDirectory() as tmpd:
            old_dir = vd.VINTED_LOGS_DIR
            vd.VINTED_LOGS_DIR = tmpd
            handler = None
            try:
                handler = vd.setup_daily_file_logger()
                self.assertIsNotNone(handler)
                logging.getLogger("ai_auditor_core").warning(
                    "Modelo verificador gemini-helium falhou: HTTP 429"
                )
                handler.flush()
                log_path = vd.get_daily_log_path(vd.local_now().date(), logs_dir=Path(tmpd))
                content = log_path.read_text(encoding="utf-8")
                self.assertIn("gemini-helium falhou: HTTP 429", content)
                errs_only = vd.filter_error_log_lines(content)
                self.assertIn("gemini-helium falhou: HTTP 429", errs_only)
            finally:
                if handler is not None:
                    vd.log.removeHandler(handler)
                    logging.getLogger("ai_auditor_core").removeHandler(handler)
                    handler.close()
                vd.VINTED_LOGS_DIR = old_dir

        # 2. Ordem de verificadores dedicada (VINTED_AI_CONFIG) promove gemini-3.8-flash e gemini-4-hydrogen à frente de gemini-helium
        cfg = vd.build_vinted_ai_config()
        self.assertEqual(cfg["openrouter_timeout_seconds"], 45)
        client = core.MultiProviderAIClient(
            config=cfg,
            api_keys={"gemini": "gem_k", "sambanova": "smb_k", "nvidia": "nv_k", "openrouter": "or_k"},
        )
        pool = client.build_verifier_pool(require_vision=True)
        self.assertLess(pool.index("gemini-3.8-flash"), pool.index("gemini-helium"))
        self.assertLess(pool.index("gemini-4-hydrogen"), pool.index("gemini-helium"))

    def test_missing_back_anti_contradiction_forces_false_and_rejects_including_openrouter(self):
        # 1. Falta de foto das costas (anti-contradição) em Ralph Lauren / Tommy Jeans e fallback openrouter/free
        for brand, title, overrides in (
            (
                "Ralph Lauren",
                "Camisa Polo Ralph Lauren azul L",
                {
                    "verdict": "Camisa em bom estado, mas falta a fotografia completa das costas.",
                    "fit_note": "Pedir medidas ao vendedor.",
                },
            ),
            (
                "Tommy Jeans",
                "Camisola Tommy Jeans cinzenta L",
                {
                    "summary": "Camisola limpa, tamanho L.",
                    "action_measures": "Falta apenas foto das costas; confirmar medidas.",
                },
            ),
        ):
            res = vd._format_audit(
                _valid_audit(
                    category="top",
                    score=8,
                    has_full_front=True,
                    has_full_back=True,
                    **overrides,
                ),
                source="openrouter:openrouter/free",
                used_vision=True,
                photos_analyzed=5,
                door_price=19.95,
                brand=brand,
                title=title,
                photo_count=5,
            )
            self.assertFalse(res["has_full_back"], overrides)
            self.assertFalse(res["approved"], overrides)
            self.assertTrue(
                any(
                    "Falta fotografia completa da frente/costas ou peça dobrada/amarrotada/cortada" in r
                    for r in res["audit_gate_reasons"]
                ),
                overrides,
            )

    def test_folded_or_wrinkled_garment_forces_has_full_front_false_and_rejects(self):
        # 2. Chinos Uniqlo pretos com "pernas dobradas" ou sweatshirt Lacoste "peça amarrotada"
        res_folded = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                pants_label_size="44",
                pants_waist_w_equiv=34,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=44.5,
                outseam_cm=106.0,
                thigh_flat_cm=32.0,
                has_full_front=True,
                has_full_back=True,
                verdict="Chinos Uniqlo pretos fotografados com pernas dobradas sobre si próprias.",
            ),
            door_price=18.90,
            brand="Uniqlo",
            title="Chinos Uniqlo pretos 44",
            size="44",
            photo_count=6,
        )
        self.assertFalse(res_folded["has_full_front"])
        self.assertFalse(res_folded["approved"])

        res_wrinkled = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_full_front=True,
                has_full_back=True,
                summary="Sweatshirt Lacoste T5, mas peça muito amarrotada sobre a cama.",
            ),
            door_price=19.95,
            brand="Lacoste",
            title="Sweatshirt Lacoste T5 azul",
            photo_count=6,
        )
        self.assertFalse(res_wrinkled["has_full_front"])
        self.assertFalse(res_wrinkled["approved"])
        # Verifica também enquadramento cortado (mangas/punhos/bainha fora do enquadramento)
        res_cropped = vd._format_audit(
            _valid_audit(
                category="top",
                score=8,
                has_full_front=True,
                has_full_back=True,
                summary="Camisola limpa, mas mangas cortadas fora do enquadramento.",
            ),
            source="openrouter:openrouter/free",
            used_vision=True,
            photos_analyzed=5,
            door_price=19.95,
            brand="Gant",
            title="Camisola Gant azul L",
            photo_count=5,
        )
        self.assertFalse(res_cropped["has_full_front"])
        self.assertFalse(res_cropped["approved"])

    def test_tommy_recent_legacy_url_with_year_2023_not_rejected_for_age(self):
        # 3. Tommy Jeans recente com www.tommy.com + production_year=2023 (0623) e has_qr_code=False
        self.assertEqual(vd._parse_production_year("0623"), 2023)
        self.assertEqual(vd._parse_production_year("8/08"), 2008)
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_tommy_legacy_url=True,
                production_year=2023,
                has_qr_code=False,
                is_old_collection=False,
            ),
            door_price=19.95,
            brand="Tommy Jeans",
            title="Sweatshirt Tommy Jeans L",
            description="Etiqueta interior com www.tommy.com e código 0623",
            photo_count=6,
        )
        self.assertFalse(res["is_old_collection"])
        self.assertTrue(res["has_tommy_legacy_url"])
        self.assertTrue(res["approved"])

    def test_tommy_recent_legacy_url_with_qr_code_and_no_year_not_rejected_for_age(self):
        # 4. Pulôver Tommy Hilfiger bordô com www.tommy.com + production_year=None + has_qr_code=True
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_tommy_legacy_url=True,
                production_year=None,
                has_qr_code=True,
                is_old_collection=False,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pullover Tommy Hilfiger bordô L",
            description="Etiqueta interior com www.tommy.com e QR code",
            photo_count=6,
        )
        self.assertFalse(res["is_old_collection"])
        self.assertTrue(res["has_qr_code"])
        self.assertTrue(res["approved"])

    def test_tommy_old_legacy_url_without_qr_or_with_year_2008_rejected(self):
        # 5. Tommy antiga: sem data e sem QR, e caso separado com production_year=2008
        res_no_qr = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_tommy_legacy_url=True,
                production_year=None,
                has_qr_code=False,
                is_old_collection=False,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pull Tommy Hilfiger L",
            photo_count=6,
        )
        self.assertTrue(res_no_qr["is_old_collection"])
        self.assertFalse(res_no_qr["approved"])

        res_2008 = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                has_tommy_legacy_url=True,
                production_year=2008,
                has_qr_code=True,
                is_old_collection=False,
            ),
            door_price=19.95,
            brand="Tommy Hilfiger",
            title="Pull Tommy Hilfiger L",
            photo_count=6,
        )
        self.assertTrue(res_2008["is_old_collection"])
        self.assertFalse(res_2008["approved"])
        self.assertTrue(any("2008" in r for r in res_2008["audit_gate_reasons"]))

    def test_ralph_lauren_old_navy_label_without_polo_or_qr_rejected(self):
        # 6. Camisa Ralph Lauren antiga com is_old_collection=True e has_qr_code=False
        res = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                production_year=None,
                has_qr_code=False,
                is_old_collection=True,
            ),
            door_price=19.95,
            brand="Ralph Lauren",
            title="Camisa Ralph Lauren azul L",
            photo_count=6,
        )
        self.assertTrue(res["is_old_collection"])
        self.assertFalse(res["approved"])
        self.assertTrue(any("coleção antiga" in r.lower() for r in res["audit_gate_reasons"]))

    def test_uniqlo_letter_waist_pants_without_outseam_rejected_and_with_valid_outseam_approved(self):
        # 7. Chinos Uniqlo letra + intervalo de cintura sem outseam -> rejeitado
        res_no_out = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                label_size_raw="L · Waist 33-36 inch / 84-92 cm",
                pants_label_size="L · Waist 33-36 inch / 84-92 cm",
                pants_waist_w_equiv=None,
                is_uniqlo_letter_waist_pants=True,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=44.0,
                outseam_cm=None,
                thigh_flat_cm=32.0,
            ),
            door_price=18.90,
            brand="Uniqlo",
            title="Chinos Uniqlo L",
            size="L",
            photo_count=6,
        )
        self.assertTrue(res_no_out["is_uniqlo_letter_waist_pants"])
        self.assertFalse(res_no_out["approved"])
        self.assertTrue(
            any(
                "Calças Uniqlo etiquetadas por letra com intervalo de cintura" in r
                for r in res_no_out["audit_gate_reasons"]
            )
        )

        # Deteção automática pelo texto Waist 33-36 / 84-92 cm mesmo com flag inicialmente False
        res_auto = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                label_size_raw="L · Waist 33-36 inch / 84-92 cm",
                pants_label_size="L · Waist 33-36 inch / 84-92 cm",
                pants_waist_w_equiv=None,
                is_uniqlo_letter_waist_pants=False,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                outseam_cm=100.0,
            ),
            door_price=18.90,
            brand="Uniqlo",
            title="Chinos Uniqlo L",
            size="L",
            photo_count=6,
        )
        self.assertTrue(res_auto["is_uniqlo_letter_waist_pants"])
        self.assertFalse(res_auto["approved"])

        # 8. Chinos Uniqlo letra + intervalo de cintura com outseam=105.0 -> não rejeitado por este gate
        #    e garante os 3 pedidos obrigatórios em fit_note/action_measures quando faltam cintura/coxa
        res_ok = vd.apply_audit_gates(
            _valid_audit(
                category="pants",
                score=8,
                label_size_raw="L · Waist 33-36 inch / 84-92 cm",
                pants_label_size="L · Waist 33-36 inch / 84-92 cm",
                pants_waist_w_equiv=None,
                is_uniqlo_letter_waist_pants=True,
                chest_cm=None,
                length_cm=None,
                shoulder_cm=None,
                waist_flat_cm=None,
                outseam_cm=105.0,
                thigh_flat_cm=None,
                fit_note="Pedir medidas em falta.",
                action_measures="Pedir medidas em falta.",
            ),
            door_price=18.90,
            brand="Uniqlo",
            title="Chinos Uniqlo L",
            size="L",
            photo_count=6,
        )
        self.assertTrue(res_ok["approved"])
        self.assertEqual(res_ok["score"], 7)
        self.assertFalse(res_ok["audit_gate_triggered"])
        fn_l = res_ok["fit_note"].lower()
        self.assertIn("cintura plana", fn_l)
        self.assertIn("coxa", fn_l)
        self.assertIn("31 cm", fn_l)
        self.assertIn("outseam", fn_l)
        self.assertEqual(res_ok["action_measures"], res_ok["fit_note"])

        # Verifica novos campos e cláusulas nos prompts (monolítico + modular Fase 1/2)
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Ralph Lauren", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Uniqlo", category="pants", stage=2),
        ):
            self.assertIn('"has_qr_code"', p_txt)
            self.assertIn('"has_tommy_legacy_url"', p_txt)
            self.assertIn('"is_uniqlo_letter_waist_pants"', p_txt)
            self.assertLess(p_txt.index('"has_qr_code"'), p_txt.rindex('"score"'))
            self.assertIn("pernas dobradas", p_txt)

    def test_vinted_native_measurements_extraction_pre_ai_filter_prompt_and_gates(self):
        import json

        # 1. Parsing multilingue do campo nativo 'Medidas' da Vinted
        self.assertEqual(vd.parse_vinted_measurements_text("L 50 cm / C 70 cm"), (50.0, 70.0))
        self.assertEqual(vd.parse_vinted_measurements_text("L 55,5 cm / C 72 cm"), (55.5, 72.0))
        self.assertEqual(vd.parse_vinted_measurements_text("W 56 cm / L 73 cm"), (56.0, 73.0))
        self.assertEqual(vd.parse_vinted_measurements_text("A 54 cm / L 71 cm"), (54.0, 71.0))
        self.assertEqual(vd.parse_vinted_measurements_text("B 57 cm / L 74 cm"), (57.0, 74.0))
        self.assertEqual(vd.parse_vinted_measurements_text("l 55 cm / L 72 cm"), (55.0, 72.0))
        self.assertEqual(vd.parse_vinted_measurements_text("Largura 50 cm / Comprimento 70 cm"), (50.0, 70.0))
        # 'L 50 cm' isolado sem segundo eixo é ambíguo entre PT e EN/ES -> não adivinha
        self.assertEqual(vd.parse_vinted_measurements_text("L 50 cm"), (None, None))

        # 2. Extração a partir de __NEXT_DATA__, Next.js RSC (__next_f.push) e DOM HTML
        padding = " " * 500
        html_next = (
            f'<html><body>{padding}<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({
                "props": {
                    "item": {
                        "id": "11337163827",
                        "title": "Sweat Vermelha Mike Davis",
                        "description": "Cor: Vermelha",
                        "measurement_width": 50,
                        "measurement_length": 70,
                        "photos": [{"url": "https://images1.vinted.net/t/a.jpg"}],
                    }
                }
            })
            + "</script></body></html>"
        )
        d_next = vd.parse_vinted_item_html(html_next, vinted_id="11337163827")
        self.assertEqual(d_next["measurement_width_cm"], 50.0)
        self.assertEqual(d_next["measurement_length_cm"], 70.0)
        self.assertEqual(d_next["measurements"], "L 50 cm / C 70 cm")

        rsc_payload = json.dumps(
            '{"item_attributes":[{"code":"measurements","title":"Medidas","value":"L 50 cm / C 70 cm"}]}'
        )
        html_rsc = f"<html><body>{padding}<script>self.__next_f.push([1, {rsc_payload}])</script></body></html>"
        d_rsc = vd.parse_vinted_item_html(html_rsc, vinted_id="11337163827")
        self.assertEqual(d_rsc["measurement_width_cm"], 50.0)
        self.assertEqual(d_rsc["measurement_length_cm"], 70.0)
        self.assertEqual(d_rsc["measurements"], "L 50 cm / C 70 cm")

        html_dom = (
            f'<html><body>{padding}'
            '<div data-testid="item-attributes-measurements"><span>L 55 cm / C 72 cm</span></div>'
            "</body></html>"
        )
        d_dom = vd.parse_vinted_item_html(html_dom, vinted_id="11337163827")
        self.assertEqual(d_dom["measurement_width_cm"], 55.0)
        self.assertEqual(d_dom["measurement_length_cm"], 72.0)

        # 3. Caso real Mike Davis (L 50 cm / C 70 cm) -> bloqueado a 0 € ANTES da IA
        watch_md = {
            "id": "mike_davis",
            "name": "Mike Davis — Geral (Homem · L)",
            "max_landed_price": 24.0,
            "market_ref_price": 55.0,
            "allowed_sizes": ["L"],
            "min_condition": "Muito bom",
        }
        item_md_narrow = {
            "vinted_id": "11337163827",
            "title": "Sweat Vermelha Mike Davis",
            "description": "Cor: Vermelha. Tamanho: L",
            "brand": "Mike Davis",
            "size": "L",
            "condition": "Muito bom",
            "price": 12.0,
            "measurements": "L 50 cm / C 70 cm",
            "measurement_width_cm": 50.0,
            "measurement_length_cm": 70.0,
            "url": "https://www.vinted.pt/items/11337163827",
        }
        ok_narrow, reason_narrow = vd.passes_deterministic_filters(watch_md, item_md_narrow)
        self.assertFalse(ok_narrow)
        self.assertIn("50 cm", reason_narrow)
        self.assertIn("53–58 cm", reason_narrow)

        # 4. Medidas nativas válidas (L 55 cm / C 72 cm) passam, entram no prompt da IA e levantam o teto de 7/10
        item_md_ok = dict(
            item_md_narrow,
            measurements="L 55 cm / C 72 cm",
            measurement_width_cm=55.0,
            measurement_length_cm=72.0,
        )
        ok_valid, reason_valid = vd.passes_deterministic_filters(watch_md, item_md_ok)
        self.assertTrue(ok_valid, reason_valid)

        prompt_txt = vd.build_item_audit_prompt(watch_md, item_md_ok, num_photos=6)
        self.assertIn("- Medidas nativas Vinted: L 55 cm / C 72 cm", prompt_txt)

        res_gates = vd.apply_audit_gates(
            _valid_audit(category="top", score=8, chest_cm=None, length_cm=None, has_measurements=False),
            door_price=16.80,
            brand="Mike Davis",
            title="Sweat Vermelha Mike Davis",
            photo_count=6,
            native_width_cm=55.0,
            native_length_cm=72.0,
        )
        self.assertTrue(res_gates["approved"])
        self.assertEqual(res_gates["score"], 8)
        self.assertEqual(res_gates["chest_cm"], 55.0)
        self.assertEqual(res_gates["length_cm"], 72.0)

        # 5. Calças com entreperna L32 (81.5 cm) no campo nativo NÃO sofrem falso bloqueio pré-IA
        self.assertIsNone(
            vd.should_skip_before_ai(
                title="Jean Uniqlo Slim Straight W35 L32",
                brand="Uniqlo",
                size="W35",
                photo_count=5,
                door_price=16.80,
                measurements="L 44 cm / C 81.5 cm",
                measurement_width_cm=44.0,
                measurement_length_cm=81.5,
            )
        )

    def test_shirt_inch_collar_16_5_sleeve_34_35_vs_32_33_and_bad_collars(self):
        watch_rl = {
            "id": "rl",
            "name": "Ralph Lauren — Geral (Homem · L)",
            "max_landed_price": 24.0,
            "market_ref_price": 55.0,
            "allowed_sizes": ["L"],
            "min_condition": "Muito bom",
        }
        # 1. Camisa 16½ com manga 34/35 -> aceite no pré-filtro e em size_matches_watch
        ok_34_35, reason_ok = vd.passes_deterministic_filters(
            watch_rl,
            {
                "vinted_id": "8801",
                "title": "Camisa Oxford Ralph Lauren 16½ 34/35 azul",
                "description": "Tamanho 16.5 - 34/35, algodão.",
                "brand": "Ralph Lauren",
                "size": "16½ 34/35",
                "condition": "Muito bom",
                "price": 15.0,
                "url": "https://www.vinted.pt/items/8801",
            },
        )
        self.assertTrue(ok_34_35, reason_ok)

        # 2. Camisa 16½ com manga 32/33 ou colarinho fora de 16–16½ -> bloqueada a 0 €
        for bad_title, bad_size, bad_desc in (
            ("Camisa Oxford Ralph Lauren 16½ 32/33 azul", "L", ""),
            ("Camisa Gant azul", "16.5 32/33", ""),
            ("Camisa Ralph Lauren L", "L", "Etiqueta 16 1/2 - 32/33"),
            ("Camisa Ralph Lauren 15½ 34/35", "L", ""),
            ("Camisa Ralph Lauren 17½ 34/35", "L", ""),
        ):
            skip = vd.should_skip_before_ai(
                title=bad_title,
                brand="Ralph Lauren",
                size=bad_size,
                description=bad_desc,
                photo_count=6,
                door_price=19.95,
            )
            self.assertIsNotNone(skip, f"Devia rejeitar {(bad_title, bad_size, bad_desc)}")

        # 3. Etiqueta 16½ 32/33 detetada apenas pela IA em label_size_raw -> rejeitada em apply_audit_gates
        res_gate_32_33 = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                label_size_raw="16½ 32/33",
            ),
            door_price=19.95,
            brand="Ralph Lauren",
            title="Camisa Ralph Lauren azul L",
            photo_count=6,
        )
        self.assertFalse(res_gate_32_33["approved"])
        self.assertTrue(any("32/33" in r for r in res_gate_32_33["audit_gate_reasons"]))

    def test_ai_sport_anti_contradiction_in_verdict_and_dark_denim_fade_prompt_clauses(self):
        # 1. Caso real Lacoste: título genérico "Haut Lacoste", mas a IA escreve "casaco de fato de treino" no verdict
        res_tracksuit = vd._format_audit(
            _valid_audit(
                category="top",
                score=7,
                verdict="Sobretudo/casaco de fato de treino Lacoste em algodão 100% confirmado na etiqueta interior, tamanho FR5/US L.",
                fit_note="Pedir medidas axila a axila e comprimento nas costas.",
            ),
            source="gemini-4-hydrogen",
            used_vision=True,
            photos_analyzed=5,
            door_price=22.05,
            brand="Lacoste",
            title="Haut Lacoste",
            photo_count=5,
        )
        self.assertFalse(res_tracksuit["approved"])
        self.assertLessEqual(res_tracksuit["score"], 5)
        self.assertTrue(any("desportiva/polar" in r for r in res_tracksuit["audit_gate_reasons"]))

        # 2. Negação ou styling_note não podem provocar falsos bloqueios
        res_clean_neg = vd._format_audit(
            _valid_audit(
                category="top",
                score=8,
                verdict="Sweatshirt Lacoste em 100% algodão, corte limpo sem aspeto de fato de treino.",
                fit_note="Medidas confirmadas (56x73 cm).",
                styling_note="Combina com chinos bege ou calções de algodão no verão.",
            ),
            source="gemini-4-hydrogen",
            used_vision=True,
            photos_analyzed=5,
            door_price=19.95,
            brand="Lacoste",
            title="Sweatshirt Lacoste T5",
            photo_count=5,
        )
        self.assertTrue(res_clean_neg["approved"])
        self.assertEqual(res_clean_neg["score"], 8)

        # 3. Verifica cláusulas de ganga escura e camisa 16½ nos prompts (monolítico + modular Fase 1/2)
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Ralph Lauren", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Uniqlo", category="pants", stage=2),
        ):
            self.assertIn("ganga escura", p_txt.lower())
            self.assertIn("joelhos", p_txt.lower())
        for p_top in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Ralph Lauren", category="top", stage=1),
        ):
            self.assertIn("16½", p_top)
            self.assertIn("34/35", p_top)
            self.assertIn("32/33", p_top)

    def test_stage2_402_exhaustion_gemini_demotion_timeout_quota_and_groq_guard(self):
        from unittest import mock
        import requests as _req
        import ai_auditor_core as core

        # 1. Timeout default em vinted_deals.py subiu para 50s
        self.assertGreaterEqual(vd.GEMINI_REQUEST_TIMEOUT, 50)

        # 2. HTTP 402 retira modelo do pool imediatamente e regista na quota
        recorded = []

        class _QuotaStub:
            def record_ai(self, provider, model, ok=True, is_429=False, **kw):
                recorded.append((provider, model, ok, is_429))

        cfg = {
            "priority_verifiers": ["gemini-4-hydrogen", "gemini-3.8-flash"],
            "verifier_models": ["sambanova:gemma-4-31B-it"],
            "fallback_verifiers": ["openrouter:openrouter/free"],
            "external_vision_enabled": True,
            "external_vision_models": ["sambanova:gemma-4-31B-it"],
            "gemini_timeout_seconds": 50,
            "sambanova_timeout_seconds": 45,
            "openrouter_timeout_seconds": 45,
        }
        client = core.MultiProviderAIClient(
            config=cfg,
            api_keys={"gemini": "gk", "sambanova": "sk", "openrouter": "ok"},
            quota_tracker=_QuotaStub(),
            demote_after_5xx=2,
        )

        class _FakeResp:
            def __init__(self, code, headers=None, payload=None):
                self.status_code = code
                self.headers = headers or {}
                self._payload = payload or {}

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise _req.HTTPError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        with mock.patch.object(core.requests, "post", return_value=_FakeResp(402)):
            with self.assertRaises(RuntimeError):
                client._call_openai_compat("sambanova", "gemma-4-31B-it", "sys", "usr", [b"img"])
        self.assertIn("sambanova:gemma-4-31B-it", client.exhausted)
        self.assertNotIn("sambanova:gemma-4-31B-it", client.build_verifier_pool(require_vision=True))
        self.assertIn(("sambanova", "gemma-4-31B-it", False, False), recorded)

        # 3. 2 timeouts em gemini-4-hydrogen despromovem-no efetivamente (sem mismatch gemini: prefixo) e registam quota
        with mock.patch.object(core.requests, "post", side_effect=_req.exceptions.ReadTimeout("timed out")):
            for _ in range(2):
                with self.assertRaises(_req.exceptions.ReadTimeout):
                    client._call_gemini_model("gemini-4-hydrogen", "sys", "usr", [b"img"])
        pool_after = client.build_verifier_pool(require_vision=True)
        self.assertEqual(pool_after[0], "gemini-3.8-flash")
        self.assertEqual(pool_after[-1], "gemini-4-hydrogen")
        self.assertEqual(
            sum(1 for r in recorded if r == ("gemini", "gemini-4-hydrogen", False, False)),
            2,
        )

        # 4. Sem AI_GROQ_MODEL definido, Fase 1 não desperdiça chamada à Groq Vision quando Gemini falha
        watch = {"id": "gant", "name": "Gant — Geral (Homem · L)", "market_ref_price": 55.0}
        item = {
            "vinted_id": "99101",
            "title": "Sweatshirt Gant L",
            "brand": "Gant",
            "size": "L",
            "condition": "Muito bom",
            "price": 15.0,
            "description": "",
            "url": "https://www.vinted.pt/items/99101",
            "photo_urls": ["https://images1.vinted.net/t/a.jpg"] * 5,
            "total_photos_found": 5,
        }
        with mock.patch.object(vd, "GROQ_API_KEY", "grq_test"),              mock.patch.object(vd, "AI_GROQ_MODEL", ""),              mock.patch.object(vd, "OPENROUTER_API_KEY", ""),              mock.patch.object(vd, "call_gemini", side_effect=RuntimeError("HTTP 503")),              mock.patch.object(vd, "call_groq_vision") as m_groq:
            out = vd.audit_deal_with_ai(watch, item, [b"jpg"] * 5)
            self.assertFalse(out["approved"])
            m_groq.assert_not_called()

    def test_stage2_lite_and_self_validation_cap_score_at_7_but_preserve_rejection(self):
        import json
        from unittest import mock

        watch = {"id": "gant", "name": "Gant — Geral (Homem · L)", "market_ref_price": 55.0}
        item = {
            "vinted_id": "99202",
            "title": "Sweatshirt Gant algodão L",
            "brand": "Gant",
            "size": "L",
            "condition": "Muito bom",
            "price": 14.0,
            "description": "",
            "url": "https://www.vinted.pt/items/99202",
            "photo_urls": ["https://images1.vinted.net/t/a.jpg"] * 5,
            "total_photos_found": 5,
        }
        photos = [b"fake_jpg"] * 5
        s1_ok_json = json.dumps(_valid_audit(approved=True, score=9, chest_cm=55.0, length_cm=72.0))

        # 1. Fase 1 em 3.5-flash-lite + Fase 2 em 3.1-flash-lite (modelo lite) -> aprova com teto 7 e badge `~`
        s2_lite_ok = vd._format_audit(
            _valid_audit(approved=True, score=9, chest_cm=55.0, length_cm=72.0),
            source="gemini-3.1-flash-lite",
            used_vision=True,
            photos_analyzed=5,
            door_price=18.90,
            brand="Gant",
            title=item["title"],
            photo_count=5,
        )
        s2_lite_ok["stage2_model"] = "gemini-3.1-flash-lite"

        pipe_lite = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "_LAST_AI_MODEL_USED", "gemini-3.5-flash-lite"),              mock.patch.object(vd, "run_stage2_verification", return_value=dict(s2_lite_ok)):
            out_lite = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_lite)
        self.assertTrue(out_lite["approved"])
        self.assertEqual(out_lite["score"], 7)
        self.assertEqual(out_lite["stage2_status"], "confirmed_lite")
        self.assertIn("2.ª verificação em modelo lite", out_lite["score_cap_reasons"])
        cap_lite = vd._build_deal_caption(watch, item, out_lite, rank=1, total_sent=1, total_approved=1)
        self.assertIn("~ gemini-3.1-flash-lite", cap_lite)
        self.assertNotIn("✓ gemini-3.1-flash-lite", cap_lite)

        # 2. Auto-validação (mesmo modelo na Fase 1 e Fase 2) -> aprova com teto 7 e motivo de auto-validação
        pipe_self = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "_LAST_AI_MODEL_USED", "gemini-3.1-flash-lite"),              mock.patch.object(vd, "run_stage2_verification", return_value=dict(s2_lite_ok)):
            out_self = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_self)
        self.assertTrue(out_self["approved"])
        self.assertEqual(out_self["score"], 7)
        self.assertEqual(out_self["stage2_status"], "confirmed_lite")
        self.assertIn("auto-validação na Fase 2", out_self["score_cap_reasons"])

        # 3. Se o modelo lite na Fase 2 (1280px adversarial) REFUTAR, a rejeição mantém-se efetiva
        s2_lite_rej = vd._format_audit(
            _valid_audit(approved=False, score=4, has_visible_defect_or_fade=True),
            source="gemini-3.1-flash-lite",
            used_vision=True,
            photos_analyzed=5,
            door_price=18.90,
            brand="Gant",
            title=item["title"],
            photo_count=5,
        )
        s2_lite_rej["stage2_model"] = "gemini-3.1-flash-lite"
        pipe_rej = vd.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        with mock.patch.object(vd, "call_gemini", return_value=(s1_ok_json, True, 5)),              mock.patch.object(vd, "_LAST_AI_MODEL_USED", "gemini-3.1-flash-lite"),              mock.patch.object(vd, "run_stage2_verification", return_value=s2_lite_rej):
            out_rej = vd.audit_deal_with_ai(watch, item, photos, pipeline=pipe_rej)
        self.assertFalse(out_rej["approved"])
        self.assertLessEqual(out_rej["score"], 5)
        self.assertEqual(out_rej["stage2_status"], "rejected")

    def test_requesty_vision_stage1_fallback_stage2_pool_independent_confirm_and_429(self):
        import json
        from unittest import mock
        import requests as _req
        import ai_auditor_core as core

        # 1. Parsing e capacidade de visão Requesty
        self.assertEqual(core.parse_model_spec("requesty:google/gemma-4-31b-it"), ("requesty", "google/gemma-4-31b-it"))
        self.assertTrue(core.is_vision_capable_model("requesty:google/gemma-4-31b-it"))

        # 2. Sem REQUESTY_API_KEY, o modelo fica fora do pool sem erro
        cfg = vd.build_vinted_ai_config()
        with mock.patch.dict(os.environ, {"REQUESTY_API_KEY": ""}, clear=False):
            c_nokey = core.MultiProviderAIClient(config=cfg, api_keys={"gemini": "gk", "openrouter": "ok"})
            self.assertNotIn("requesty:google/gemma-4-31b-it", c_nokey.build_verifier_pool(require_vision=True))

        # 3. Chamada Requesty na Fase 2 via MultiProviderAIClient usa router.requesty.ai e regista quota
        recorded = []

        class _QuotaStub:
            def record_ai(self, provider, model, ok=True, is_429=False, **kw):
                recorded.append((provider, model, ok, is_429))

        class _FakeResp:
            def __init__(self, code, payload=None):
                self.status_code = code
                self.ok = 200 <= code < 300
                self.headers = {}
                self._payload = payload or {}

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise _req.HTTPError(f"HTTP {self.status_code}")

            def json(self):
                return self._payload

        c_req = core.MultiProviderAIClient(
            config=cfg,
            api_keys={"requesty": "req_secret_123456"},
            quota_tracker=_QuotaStub(),
        )
        ok_body = {
            "choices": [{"message": {"content": json.dumps(_valid_audit(approved=True, score=8))}}],
            "usage": {"total_tokens": 1234},
        }
        with mock.patch.object(core.requests, "post", return_value=_FakeResp(200, ok_body)) as m_post:
            parsed, lbl, n_sent = c_req.invoke_json_pool(
                ["requesty:google/gemma-4-31b-it"],
                "sys",
                "usr",
                photos_bytes=[b"img1", b"img2"],
            )
        self.assertEqual(lbl, "requesty:google/gemma-4-31b-it")
        self.assertEqual(n_sent, 2)
        self.assertTrue(parsed["approved"])
        self.assertEqual(m_post.call_args[0][0], "https://router.requesty.ai/v1/chat/completions")
        self.assertIn(("requesty", "google/gemma-4-31b-it", True, False), recorded)

        # 4. Fase 1 (3.1-flash-lite) + Fase 2 (requesty:google/gemma-4-31b-it) -> travão de rigor <= 7 (confirmed_lite)
        pipe_indep = core.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        res_indep = pipe_indep.run(
            stage1_fn=lambda: {"approved": True, "score": 9, "stage1_model": "gemini-3.1-flash-lite"},
            stage2_fn=lambda s1: {"approved": True, "score": 9, "stage2_model": "requesty:google/gemma-4-31b-it"},
        )
        self.assertEqual(res_indep["stage2_status"], "confirmed_lite")
        self.assertEqual(res_indep["score"], 7)
        self.assertIn("2.ª verificação em modelo gemma-4", res_indep["score_cap_reasons"])

        # 5. Auto-validação Requesty (Fase 1 e Fase 2 iguais) -> teto 7 (confirmed_lite)
        pipe_self = core.TwoStageAuditPipeline(max_stage2_per_run=4, stage2_enabled=True, min_stage1_score=7)
        res_self = pipe_self.run(
            stage1_fn=lambda: {"approved": True, "score": 9, "stage1_model": "requesty:google/gemma-4-31b-it"},
            stage2_fn=lambda s1: {"approved": True, "score": 9, "stage2_model": "requesty:google/gemma-4-31b-it"},
        )
        self.assertEqual(res_self["stage2_status"], "confirmed_lite")
        self.assertEqual(res_self["score"], 7)

        # 6. Fase 1 usa Requesty antes do OpenRouter quando Gemini falha + mascara segredo nos logs
        watch = {"id": "gant", "name": "Gant — Geral (Homem · L)", "market_ref_price": 55.0}
        item = {
            "vinted_id": "99303",
            "title": "Sweatshirt Gant algodão L",
            "brand": "Gant",
            "size": "L",
            "condition": "Muito bom",
            "price": 14.0,
            "description": "",
            "url": "https://www.vinted.pt/items/99303",
            "photo_urls": ["https://images1.vinted.net/t/a.jpg"] * 5,
            "total_photos_found": 5,
        }
        s1_req_json = json.dumps(_valid_audit(approved=True, score=8, chest_cm=55.0, length_cm=72.0))
        pipe_s1 = vd.TwoStageAuditPipeline(max_stage2_per_run=0, stage2_enabled=False, min_stage1_score=7)
        with mock.patch.object(vd, "REQUESTY_API_KEY", "req_super_secret_key"),              mock.patch.object(vd, "_REQUESTY_EXHAUSTED", False),              mock.patch.object(vd, "GROQ_API_KEY", ""),              mock.patch.object(vd, "OPENROUTER_API_KEY", "or_test"),              mock.patch.object(vd, "call_gemini", side_effect=RuntimeError("HTTP 503")),              mock.patch.object(vd, "call_requesty_vision", return_value=(s1_req_json, True, 5)) as m_req,              mock.patch.object(vd, "call_openrouter_vision") as m_or:
            self.assertNotIn("req_super_secret_key", vd.sanitize_log_text("erro com req_super_secret_key"))
            out_s1 = vd.audit_deal_with_ai(watch, item, [b"jpg"] * 5, pipeline=pipe_s1)
            self.assertTrue(out_s1["approved"])
            self.assertEqual(out_s1["source"], "requesty")
            m_req.assert_called_once()
            m_or.assert_not_called()

        # 7. HTTP 429 em call_requesty_vision marca _REQUESTY_EXHAUSTED=True
        with mock.patch.object(vd, "REQUESTY_API_KEY", "req_key_429"),              mock.patch.object(vd, "_REQUESTY_EXHAUSTED", False),              mock.patch.object(vd.requests, "post", return_value=_FakeResp(429)):
            with self.assertRaises(_req.HTTPError):
                vd.call_requesty_vision("prompt", [b"jpg"])
            self.assertTrue(vd._REQUESTY_EXHAUSTED)

    def test_custom_slim_fit_shirt_fitted_striped_and_tommy_kreuzlingen_blocked(self):
        # 1. Camisa Tommy Tailored Fitted às riscas (caso real italiano) bloqueada a 0 €
        for title, brand, desc in (
            ("Camicia Tommy Hilfiger Uomo Taglia L 41/16 Tailored Fitted Azzurra a Righe", "Tommy Hilfiger", ""),
            ("Camicia Tommy Hilfiger azzurra a righe L", "Tommy Hilfiger", ""),
            ("Chemise Gant rayures bleu L", "Gant", ""),
            ("Camisa Ralph Lauren às riscas L", "Ralph Lauren", ""),
            ("Camisa Tommy Hilfiger Fitted branca L", "Tommy Hilfiger", ""),
            ("Polo Ralph Lauren herenshirt Custom Slim Fit maat L", "Ralph Lauren", ""),
            ("Camisa Tommy Hilfiger L", "Tommy Hilfiger", "Etiqueta Sonnenwiesenstr 21 Kreuzlingen"),
        ):
            skip = vd.should_skip_before_ai(
                title=title,
                brand=brand,
                description=desc,
                size="L",
                photo_count=6,
                door_price=18.50,
            )
            self.assertIsNotNone(skip, f"Devia bloquear a 0 €: {title!r}")

        # 2. Camisa Oxford lisa Slim Fit da Ralph Lauren (sem Fitted/Custom Slim/Riscas) NÃO é bloqueada
        self.assertIsNone(
            vd.should_skip_before_ai(
                title="Camicia Polo Ralph Lauren Oxford beige Slim Fit - Taglia L",
                brand="Ralph Lauren",
                size="L",
                photo_count=6,
                door_price=19.95,
            )
        )

        # 3. Gates pós-IA bloqueiam Custom Slim Fit na etiqueta, camisa Fitted na etiqueta e Kreuzlingen/SWITZERLAND
        res_csf = vd.apply_audit_gates(
            _valid_audit(category="top", score=8, label_size_raw="L/G CUSTOM SLIM FIT"),
            door_price=15.00,
            brand="Ralph Lauren",
            title="Ralph Lauren herenshirt maat L",
            photo_count=6,
        )
        self.assertFalse(res_csf["approved"])
        self.assertTrue(any("Custom Slim Fit" in r for r in res_csf["audit_gate_reasons"]))

        res_fitted = vd.apply_audit_gates(
            _valid_audit(category="top", score=8, label_size_raw="41/16 Fitted"),
            door_price=17.32,
            brand="Tommy Hilfiger",
            title="Camicia Tommy Hilfiger L 41/16",
            photo_count=6,
        )
        self.assertFalse(res_fitted["approved"])
        self.assertTrue(any("Fitted" in r for r in res_fitted["audit_gate_reasons"]))

        res_krz = vd.apply_audit_gates(
            _valid_audit(
                category="top",
                score=8,
                is_old_collection=False,
                age_markers_found="Sonnenwiesenstr. 21 CH 8280 Kreuzlingen SWITZERLAND",
            ),
            door_price=17.32,
            brand="Tommy Hilfiger",
            title="Camisa Tommy Hilfiger azul L",
            photo_count=6,
        )
        self.assertFalse(res_krz["approved"])
        self.assertTrue(res_krz["is_old_collection"])
        self.assertTrue(any("Kreuzlingen" in r for r in res_krz["audit_gate_reasons"]))

        # 4. Prompts (monolítico e modulares) contêm as novas cláusulas
        for p_txt in (
            vd.AUDITOR_SYSTEM_PROMPT,
            vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1),
            vd.build_vinted_system_prompt(brand="Ralph Lauren", category="top", stage=2),
        ):
            self.assertIn("Custom Slim Fit", p_txt)
            self.assertIn("Fitted", p_txt)
        self.assertIn("Kreuzlingen", vd.build_vinted_system_prompt(brand="Tommy Hilfiger", category="top", stage=1))
        self.assertIn("RN 41381", vd.build_vinted_system_prompt(brand="Ralph Lauren", category="top", stage=1))

    def test_repost_signature_dedup_7_days_generic_safety_price_drop_and_10k_seen_cap(self):
        from datetime import datetime, timedelta, timezone

        self.assertGreaterEqual(vd.MAX_SEEN_ENTRIES, 10000)
        self.assertEqual(vd.REPOST_DEDUP_DAYS, 7)

        seen = {}
        item_orig = {
            "vinted_id": "11319990166",
            "title": "Casaco Sacoor Azul",
            "brand": "Sacoor Brothers",
            "size": "L",
            "price": 17.50,
            "description": "Casaco azul marinho em excelente estado usado poucas vezes.",
        }
        seen[item_orig["vinted_id"]] = {"ts": vd.iso_now(), "price": 17.50, "watch": "sacoor"}
        vd.record_repost_signature(seen, item_orig, 17.50, item_orig["vinted_id"], include_description=False)
        vd.record_repost_signature(seen, item_orig, 17.50, item_orig["vinted_id"], include_description=True)

        # 1. Republicação idêntica com novo vinted_id ao mesmo preço -> bloqueada
        item_repost = dict(item_orig, vinted_id="11399999999")
        self.assertFalse(vd.should_evaluate_item(item_repost["vinted_id"], 17.50, seen, item=item_repost))

        # 2. Republicação com queda de preço >= 15% (17.50 -> 14.50) -> permitida
        self.assertTrue(vd.should_evaluate_item(item_repost["vinted_id"], 14.50, seen, item=item_repost))

        # 3. Republicação após expirarem os 7 dias -> permitida
        future_dt = datetime.now(timezone.utc) + timedelta(days=8)
        is_rep_old, _ = vd.is_recent_repost(seen, item_repost, 17.50, include_description=False, now_dt=future_dt)
        self.assertFalse(is_rep_old)

        # 4. Título genérico ("Pull Ralph Lauren") NÃO bloqueia no catálogo (evita falsos positivos entre vendedores),
        #    mas bloqueia no pós-detalhe se a descrição for idêntica!
        item_gen1 = {
            "vinted_id": "20001",
            "title": "Pull Ralph Lauren",
            "brand": "Ralph Lauren",
            "size": "L",
            "price": 15.0,
            "description": "Camisola usada duas vezes, envio rapido em 24h.",
        }
        item_gen2_other_seller = dict(item_gen1, vinted_id="20002", description="Outro vendedor completamente diferente.")
        item_gen2_repost = dict(item_gen1, vinted_id="20003")

        self.assertIsNone(vd.build_repost_signature(item_gen1, include_description=False))
        vd.record_repost_signature(seen, item_gen1, 15.0, item_gen1["vinted_id"], include_description=True)

        self.assertTrue(vd.should_evaluate_item("20002", 15.0, seen, item=item_gen2_other_seller))
        is_rep_other, _ = vd.is_recent_repost(seen, item_gen2_other_seller, 15.0, include_description=True)
        self.assertFalse(is_rep_other)
        is_rep_same_desc, _ = vd.is_recent_repost(seen, item_gen2_repost, 15.0, include_description=True)
        self.assertTrue(is_rep_same_desc)

    def test_vinted_decoupled_stage1_lite_isolation_and_stage2_vision_config(self):
        from unittest import mock
        import ai_auditor_core as core

        # 1. Stage 1 discovery: promove 3.1-flash-lite sobre 3.5-flash-lite e isola Fase 1 nos flash-lite
        #    (impede transbordo para 3.8-flash / 3.7-flash / 3.6-flash / gemma-4 que pertencem à Fase 2)
        fake_models_resp = mock.MagicMock()
        fake_models_resp.raise_for_status.return_value = None
        fake_models_resp.json.return_value = {
            "models": [
                {"name": "models/gemini-3.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.1-flash-lite-preview", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.1-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.5-flash-lite", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.7-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.6-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemma-4-31b-it", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        with mock.patch.object(vd, "_GEMINI_MODELS_CACHE", None),              mock.patch.object(vd, "AI_GEMINI_MODEL", ""),              mock.patch.object(vd.requests, "get", return_value=fake_models_resp):
            s1_pool = vd.discover_gemini_models()

        self.assertEqual(
            s1_pool,
            ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite-preview"],
        )
        for forbidden in ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-2.5-flash-lite", "gemma-4-31b-it"):
            self.assertNotIn(forbidden, s1_pool)

        # 2. Stage 2 dedicado (VINTED_AI_CONFIG) independente de filters.json, com timeouts 65s/70s e 1024px
        self.assertEqual(vd.STAGE2_IMAGE_MAX_DIM, 1024)
        self.assertEqual(vd.STAGE2_IMAGE_QUALITY, 85)
        cfg = vd.build_vinted_ai_config()
        self.assertEqual(cfg["gemini_timeout_seconds"], 65)
        self.assertEqual(cfg["requesty_timeout_seconds"], 70)
        self.assertEqual(cfg["openrouter_timeout_seconds"], 45)

        client = core.MultiProviderAIClient(
            config=cfg,
            api_keys={
                "gemini": "gk",
                "requesty": "rk",
                "openrouter": "ok",
                "nvidia": "nk",
                "sambanova": "sk",
                "groq": "grk",
            },
        )
        s2_pool = client.build_verifier_pool(require_vision=True)
        self.assertEqual(
            s2_pool,
            [
                "gemini-3.8-flash",
                "gemini-4-hydrogen",
                "gemini-3.6-flash",
                "gemini-helium",
                "requesty:google/gemma-4-31b-it",
                "gemini-3.1-flash-lite",
                "openrouter:openrouter/free",
            ],
        )

    def test_seller_country_extraction_portugal_corridor_filter_and_safe_fallback(self):
        import json

        # 1. Rota padrão de Portugal configurada
        self.assertEqual(vd.ALLOWED_SELLER_COUNTRIES, frozenset({"PT", "ES", "FR", "IT", "BE", "NL", "LU"}))

        # 2. Normalização multilingue e formatos 'País, Cidade, Região'
        for raw, expected in (
            ("IE", "IE"),
            ("Irlanda", "IE"),
            ("Irlanda, Mullingar, WH", "IE"),
            ("Ireland", "IE"),
            ("Países Baixos, Amsterdam-West", "NL"),
            ("Nederland", "NL"),
            ("Deutschland, Berlin", "DE"),
            ("United Kingdom", "GB"),
            ("UK", "GB"),
            ("Portugal, Guimarães", "PT"),
            ("España, Madrid", "ES"),
            ("France, Paris", "FR"),
            ("Italia, Milano", "IT"),
            ("België, Antwerpen", "BE"),
            ("Luxembourg", "LU"),
            ("Österreich", "AT"),
            ("Polska", "PL"),
            ("Mullingar, WH", None),  # Sem país explícito -> não adivinha
            ("", None),
        ):
            self.assertEqual(vd.normalize_seller_country_code(raw), expected, f"raw={raw!r}")

        # 3. Extração a partir de __NEXT_DATA__, RSC (ignorando config global 'PT' do portal) e DOM
        padding = " " * 500
        html_next_ie = (
            f'<html><body>{padding}<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({
                "props": {
                    "portal": {"country_code": "PT"},
                    "item": {
                        "id": "11383732233",
                        "title": "Gant sweatshirt",
                        "description": "Navy L",
                        "user": {
                            "login": "thomask709",
                            "country_iso_code": "IE",
                            "country_title_local": "Irlanda",
                            "city": "Mullingar",
                        },
                        "photos": [{"url": "https://images1.vinted.net/t/a.jpg"}],
                    },
                }
            })
            + "</script></body></html>"
        )
        d_next = vd.parse_vinted_item_html(html_next_ie, vinted_id="11383732233")
        self.assertEqual(d_next["seller_country_code"], "IE")
        self.assertEqual(d_next["seller_country"], "Irlanda")

        # RSC com portal/current_user em PT e seller em IE -> tem de extrair IE, nunca PT!
        rsc_payload = json.dumps(
            '{"portal":{"country_code":"PT"},"current_user":{"country_iso_code":"PT"},'
            '"user":{"login":"thomask709","country_iso_code":"IE","country_title_local":"Irlanda","city":"Mullingar"}}'
        )
        html_rsc_ie = f"<html><body>{padding}<script>self.__next_f.push([1, {rsc_payload}])</script></body></html>"
        d_rsc = vd.parse_vinted_item_html(html_rsc_ie, vinted_id="11383732233")
        self.assertEqual(d_rsc["seller_country_code"], "IE")
        self.assertEqual(d_rsc["seller_country"], "Irlanda")

        html_dom_de = (
            f'<html><body>{padding}'
            '<div data-testid="item-user-location"><span>Alemanha, München</span></div>'
            "</body></html>"
        )
        d_dom = vd.parse_vinted_item_html(html_dom_de, vinted_id="999")
        self.assertEqual(d_dom["seller_country_code"], "DE")

        # 4. Normalização de catálogo API/Apify com user.country_iso_code
        norm_items = vd.normalize_raw_vinted_items([
            {
                "id": "11383732233",
                "title": "Gant sweatshirt",
                "brand_title": "Gant",
                "size_title": "L",
                "condition": "Muito bom",
                "price": "17.00",
                "url": "/items/11383732233",
                "user": {"login": "thomask709", "country_iso_code": "IE", "country_title": "Ireland"},
            }
        ])
        self.assertEqual(norm_items[0]["seller_country_code"], "IE")
        self.assertEqual(norm_items[0]["seller_country"], "Ireland")

        # 5. Bloqueio determinístico a 0 € para países fora da rota PT (IE, DE, GB, AT, PL)
        watch_gant = {
            "id": "gant",
            "name": "Gant — Geral (Homem · L)",
            "max_landed_price": 24.0,
            "market_ref_price": 55.0,
            "allowed_sizes": ["L"],
            "min_condition": "Muito bom",
        }
        base_item = {
            "vinted_id": "11383732233",
            "title": "Gant sweatshirt",
            "description": "Azul-marinho L",
            "brand": "Gant",
            "size": "L",
            "condition": "Muito bom",
            "price": 17.0,
            "url": "https://www.vinted.pt/items/11383732233",
        }
        for bad_cc, bad_lbl in (("IE", "Irlanda"), ("DE", "Alemanha"), ("GB", "Reino Unido"), ("AT", "Áustria"), ("PL", "Polónia")):
            ok, reason = vd.passes_deterministic_filters(
                watch_gant,
                dict(base_item, seller_country_code=bad_cc, seller_country=bad_lbl),
            )
            self.assertFalse(ok, f"Devia bloquear {bad_cc}")
            self.assertIn("fora da rota PT", reason)
            self.assertIn(bad_cc, reason)

        # 6. Países permitidos (PT, ES, FR, IT, BE, NL, LU) e fallback seguro (país ausente/desconhecido) passam
        for ok_cc, ok_lbl in (
            ("PT", "Portugal"),
            ("ES", "Espanha"),
            ("FR", "França"),
            ("IT", "Itália"),
            ("BE", "Bélgica"),
            ("NL", "Países Baixos"),
            ("LU", "Luxemburgo"),
            ("", ""),
            ("", "Mullingar, WH"),
        ):
            ok, reason = vd.passes_deterministic_filters(
                watch_gant,
                dict(base_item, seller_country_code=ok_cc, seller_country=ok_lbl),
            )
            self.assertTrue(ok, f"Não devia bloquear {(ok_cc, ok_lbl)}: {reason}")

if __name__ == "__main__":
    unittest.main(verbosity=2)
