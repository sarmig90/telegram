import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True


def _load_monitor():
    for mod_name in ("ddgs", "google", "google.genai", "google.genai.errors", "google.genai.types", "httpx", "bs4"):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                stub = types.ModuleType(mod_name)
                if mod_name == "ddgs":
                    stub.DDGS = object
                elif mod_name == "bs4":
                    stub.BeautifulSoup = object
                elif mod_name == "httpx":
                    stub.Client = object
                    stub.Timeout = object
                    stub.TimeoutException = TimeoutError
                elif mod_name == "google.genai":
                    stub.Client = object
                elif mod_name == "google.genai.errors":
                    class _APIError(Exception):
                        code = 500
                    stub.APIError = _APIError
                elif mod_name == "google.genai.types":
                    class _Part:
                        @staticmethod
                        def from_bytes(data, mime_type):
                            return {"data": data, "mime_type": mime_type}
                    class _Cfg:
                        def __init__(self, **kw):
                            self.kw = kw
                    stub.Part = _Part
                    stub.GenerateContentConfig = _Cfg
                    stub.ThinkingConfig = _Cfg
                sys.modules[mod_name] = stub
                if "." in mod_name:
                    parent, child = mod_name.rsplit(".", 1)
                    if parent in sys.modules:
                        setattr(sys.modules[parent], child, stub)

    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:test_token")
    os.environ.setdefault("TELEGRAM_CHAT_ID", "-100999999")
    os.environ.setdefault("TELEGRAM_ADMIN_USER_ID", "77777")

    spec = importlib.util.spec_from_file_location("monitor_under_test", "monitor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mon = _load_monitor()


class TestMonitorAuditorIntegration(unittest.TestCase):
    def test_ai_auditor_core_imports_without_requests(self):
        import ai_auditor_core as core
        self.assertTrue(callable(core.detect_deal_category))
        self.assertTrue(callable(core.build_deal_category_rules))
        self.assertIn("model", core.FP_REASON_LABELS)
        self.assertIn("qual", core.FP_REASON_LABELS)

    def test_modular_deal_category_detection_and_rules(self):
        self.assertEqual(mon.detect_deal_category("Pack 168 Fraldas Dodot Sensitive Tamanho 3"), "consumables")
        self.assertEqual(mon.detect_deal_category("Portátil Lenovo IdeaPad Slim 5 16GB RAM 512GB SSD"), "electronics")
        self.assertEqual(mon.detect_deal_category("Perfume Dior Sauvage Eau de Parfum 100ml"), "watches_fashion")
        self.assertEqual(mon.detect_deal_category("Robot aspirador Roborock Qrevo S com base"), "home_tools")
        self.assertEqual(mon.detect_deal_category("Cadeira de camping dobrável alumínio"), "general")

        r_elec_1 = mon.build_deal_category_rules("electronics", stage=1)
        r_elec_2 = mon.build_deal_category_rules("electronics", stage=2)
        self.assertIn("layout", r_elec_1.lower())
        self.assertIn("CHECKLIST FASE 2", r_elec_2)

        r_home_2 = mon.build_deal_category_rules("home_tools", stage=2)
        self.assertIn("sem bateria", r_home_2.lower())

    def test_stage1_and_stage2_prompts_are_evidence_first_and_modular(self):
        captured_prompts = []

        class _FakeResp:
            def __init__(self, text):
                self.text = text

        class _FakeModels:
            def generate_content(self, model, contents, config):
                p_txt = contents[0] if isinstance(contents, list) else contents
                captured_prompts.append(p_txt)
                if "avaliacoes" in p_txt:
                    return _FakeResp(json.dumps({
                        "avaliacoes": [{
                            "id": "ch/1",
                            "produto": "Roborock Qrevo S",
                            "verificacao_modelo_quantidade": "Mesmo modelo com base",
                            "preco_promo_eur": 399.0,
                            "precos_mercado_encontrados": [
                                {"loja": "Worten", "preco_eur": 699.0},
                                {"loja": "Fnac", "preco_eur": 679.0},
                            ],
                            "media_90d_eur": 0.0,
                            "condicoes": "Nenhuma",
                            "fontes": "Worten 699 EUR; Fnac 679 EUR",
                            "preco_mercado_habitual_eur": 689.0,
                            "poupanca_eur": 290.0,
                            "desconto_real_pct": 42,
                            "nota_qualidade": "Boa reputação técnica na gama.",
                            "valor_compra": "alto",
                            "justificacao": "Desconto real de 42%.",
                            "minimo_historico_real": True,
                            "confianca": "alta",
                            "imperdivel": True,
                        }]
                    }))
                return _FakeResp(json.dumps({
                    "produto": "Roborock Qrevo S",
                    "verificacao_modelo_quantidade": "Mesmo modelo",
                    "preco_promo_eur": 399.0,
                    "precos_mercado_encontrados": [
                        {"loja": "Worten", "preco_eur": 699.0},
                        {"loja": "Fnac", "preco_eur": 679.0},
                    ],
                    "media_90d_eur": 0.0,
                    "notas_imagem": "",
                    "condicoes": "Nenhuma",
                    "fontes": "Worten 699 EUR; Fnac 679 EUR",
                    "preco_mercado_habitual_eur": 689.0,
                    "poupanca_eur": 290.0,
                    "desconto_real_pct": 42,
                    "justificacao": "Desconto real de 42%.",
                    "minimo_historico_real": True,
                    "confianca": "alta",
                    "imperdivel": True,
                }))

        fake_client = types.SimpleNamespace(models=_FakeModels())
        cfg = json.loads(Path("filters.json").read_text(encoding="utf-8"))
        post = {"id": "ch/1", "text": "Robot aspirador Roborock Qrevo S 399€", "url": "https://www.amazon.es/dp/B0TEST1234", "tg_url": "https://t.me/ch/1"}
        enriched = [{"title": "Worten Roborock Qrevo S", "href": "https://worten.pt/p/1", "body": "699 EUR", "page_price": "699.00 EUR", "has_text_price": True}]
        s_meta = {"queries": ["Roborock Qrevo S"], "independent_priced_domains": 2, "is_amazon_deal": True, "has_amazon_history": False}

        v1, status1 = mon.evaluate_deal_single(
            fake_client, "gemini-3.5-flash-lite", "Dezcontos.pt", post, None,
            post["url"], "B0TEST1234", enriched, s_meta, cfg, stage1_deadline=9e12,
        )
        self.assertEqual(status1, "ok")
        self.assertTrue(v1["imperdivel"])
        p1 = captured_prompts[-1]
        self.assertIn("CASA / ELETRODOMÉSTICOS / FERRAMENTAS", p1)
        self.assertLess(p1.index('"verificacao_modelo_quantidade"'), p1.rindex('"confianca"'))
        self.assertLess(p1.rindex('"confianca"'), p1.rindex('"imperdivel"'))

        cand = {
            "channel_name": "Dezcontos.pt",
            "post": post,
            "final_url": post["url"],
            "asin": "B0TEST1234",
            "is_amazon_deal": True,
            "stage1_verdict": v1,
            "compact_evidence": "- worten.pt | Roborock Qrevo S [699 EUR]",
            "search_meta": s_meta,
        }
        res_map, _st2, err2 = mon.verify_deals_batch_single(
            fake_client, None, [cand], "gemini-3.8-flash", cfg, state={}, track_metrics=False
        )
        self.assertEqual(err2, "ok")
        self.assertIn("ch/1", res_map)
        p2 = captured_prompts[-1]
        self.assertIn("Advogado do Diabo", p2)
        self.assertIn("CHECKLIST FASE 2 (CASA / FERRAMENTAS)", p2)
        self.assertLess(p2.index('"verificacao_modelo_quantidade"'), p2.rindex('"confianca"'))
        self.assertLess(p2.rindex('"confianca"'), p2.rindex('"imperdivel"'))

    def test_feedback_buttons_admin_only_callbacks_and_slash_feedback(self):
        with tempfile.TemporaryDirectory() as tmpd:
            fb_path = Path(tmpd) / "monitor_feedback.json"
            store = mon.FeedbackStore(fb_path)
            mon.MONITOR_FEEDBACK_STORE = store

            fb_key = mon.make_feedback_item_key("bilbiamtengarsada/999:Roborock Qrevo S")
            rows = mon.build_monitor_feedback_rows(fb_key, detailed=True)
            for row in rows:
                for btn in row:
                    self.assertLessEqual(len(btn["callback_data"].encode("utf-8")), 64)

            store.register_alert(
                fb_key,
                {
                    "channel": "Dezcontos.pt",
                    "brand": "Dezcontos.pt",
                    "category": "home_tools",
                    "title": "Roborock Qrevo S",
                    "door_price": 399.0,
                    "score": 42,
                    "stage1_model": "gemini-3.5-flash-lite",
                    "stage2_model": "gemini-3.8-flash",
                },
            )

            state = {"tg_update_offset": 0}
            cfg = {"admin_user_ids": ["77777"]}
            fake_updates = [
                {
                    "update_id": 500,
                    "callback_query": {
                        "id": "cq_stranger",
                        "from": {"id": 99999},
                        "data": f"mdfb:fp:price:{fb_key}",
                    },
                },
                {
                    "update_id": 501,
                    "callback_query": {
                        "id": "cq_admin",
                        "from": {"id": 77777},
                        "data": f"mdfb:good:ok:{fb_key}",
                    },
                },
                {
                    "update_id": 502,
                    "message": {
                        "message_id": 15,
                        "chat": {"id": 77777, "type": "private"},
                        "from": {"id": 77777},
                        "text": "/feedback",
                    },
                },
            ]

            sent_msgs = []
            cb_answers = []
            with mock.patch.object(mon, "fetch_telegram_updates", return_value=fake_updates),                  mock.patch.object(mon, "answer_callback_query_quiet", side_effect=lambda h, cid, txt: cb_answers.append((cid, txt))),                  mock.patch.object(mon, "send_telegram", side_effect=lambda h, html_text, **kw: sent_msgs.append(html_text)):
                mon.process_manual_messages(
                    client=None, http=None, state=state, cfg=cfg, provider_state={},
                    search_providers=["ddgs"], exa_search_type="lite",
                    stage1_models=["gemini-3.5-flash-lite"],
                    priority_verifiers=[], standard_verifiers=[], fallback_verifiers=[],
                    fallback_set=set(), disabled_stage1=set(), bad_stage1=set(),
                    stage1_deadline=9e12, run_url="",
                )

            self.assertEqual(state["tg_update_offset"], 503)
            metrics = store.get_metrics()
            self.assertEqual(metrics["total"], 1)
            self.assertEqual(metrics["good"], 1)
            self.assertEqual(metrics["precision_pct"], 100.0)
            self.assertIn("Dezcontos.pt", metrics["by_source"])
            self.assertEqual(len(cb_answers), 2)
            self.assertIn("administrador", cb_answers[0][1].lower())
            self.assertIn("Acertou", cb_answers[1][1])
            self.assertTrue(sent_msgs and "100.0%" in sent_msgs[0] and "Dezcontos.pt" in sent_msgs[0])

            status_html = mon.format_status_telegram_html(state, cfg)
            self.assertIn("Feedback IA (/feedback):</b> 1/1 (100.0%", status_html)


    def test_send_alerts_register_feedback_buttons_and_persist(self):
        cfg = json.loads(Path("filters.json").read_text(encoding="utf-8"))
        mon.MONITOR_FEEDBACK_STORE = None
        self.assertNotIn("Feedback IA (/feedback):", mon.format_status_telegram_html({}, cfg))

        with tempfile.TemporaryDirectory() as td:
            fb_file = Path(td) / "monitor_feedback.json"
            st = mon.FeedbackStore(fb_file)
            mon.MONITOR_FEEDBACK_STORE = st
            self.assertNotIn("Feedback IA (/feedback):", mon.format_status_telegram_html({}, cfg))

            captured = []
            def _fake_send(http, html_text, **kw):
                captured.append((html_text, kw))

            cand = {
                "channel_name": "Dezcontos.pt",
                "post": {
                    "id": "ch/42",
                    "text": "Portátil Lenovo IdeaPad 500€",
                    "url": "https://www.amazon.es/dp/B0TEST4242",
                    "tg_url": "https://t.me/ch/42",
                },
                "final_url": "https://www.amazon.es/dp/B0TEST4242",
                "search_meta": {"sources": ["tinysearch"], "store_links": []},
            }
            verdict = {
                "produto": "Lenovo IdeaPad Slim 5",
                "preco_promo_eur": 499.0,
                "preco_mercado_habitual_eur": 799.0,
                "desconto_real_pct": 38,
                "poupanca_eur": 300.0,
                "confianca": "alta",
                "verificacao_modelo_quantidade": "Mesmo SKU",
                "fontes": "Worten 799€",
                "justificacao": "Desconto real.",
            }
            with mock.patch.object(mon, "verify_store_links_before_send", return_value=[]), \
                 mock.patch.object(mon, "send_telegram", side_effect=_fake_send):
                mon.send_deal_alert(
                    None, cand, verdict, "Validado por gemini-3.8-flash",
                    "gemini-3.5-flash-lite", "https://github.com/r/1", {}, cfg=cfg,
                )
                cfg_nofb = dict(cfg, feedback_buttons_in_channel=False)
                mon.send_deal_alert(
                    None, cand, verdict, "Validado por gemini-3.8-flash",
                    "gemini-3.5-flash-lite", "https://github.com/r/1", {}, cfg=cfg_nofb,
                )
                mon.send_single_source_alert(
                    None, cand, verdict, "Validado por gemini-3.8-flash",
                    "gemini-3.5-flash-lite", "https://github.com/r/1", {}, cfg=cfg,
                )

            extra_rows = captured[0][1].get("extra_keyboard_rows")
            self.assertEqual(len(extra_rows), 1)
            self.assertTrue(extra_rows[0][0]["callback_data"].startswith("mdfb:good:ok:"))
            self.assertTrue(extra_rows[0][1]["callback_data"].startswith("mdfb:fp:fp:"))
            self.assertIsNone(captured[1][1].get("extra_keyboard_rows"))

            ss_rows = captured[2][1].get("extra_keyboard_rows")
            self.assertEqual(len(ss_rows), 2)
            self.assertEqual(len(ss_rows[1]), 3)

            fb_key = next(iter(st.data["pending_alerts"].keys()))
            st.record_feedback(fb_key, "fp", "price", user_id=77777)
            st.save()
            reloaded = mon.FeedbackStore(fb_file)
            self.assertEqual(reloaded.get_metrics()["total"], 1)
            self.assertEqual(reloaded.get_metrics()["fp"], 1)
            self.assertEqual(reloaded.get_metrics()["fp_reasons"], {"price": 1})
            mon.MONITOR_FEEDBACK_STORE = reloaded
            self.assertIn(
                "Feedback IA (/feedback):</b> 0/1 (0.0% precisão)",
                mon.format_status_telegram_html({}, cfg),
            )

if __name__ == "__main__":
    unittest.main(verbosity=2)
