import base64
import json
import os
import tempfile
import threading
import time
import traceback
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot
import decisions
from durable import Store
from quality import entry
import report
import research
from rich_protocol import GoogleProtocol
from http_api import APIError
from reader_fixtures import reader


class EndToEnd(unittest.TestCase):
    def test_one_job(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "jobs.db"
            db = bot.db_connect(path)
            sent = []
            notices = []
            def telegram_call(method, payload, *_):
                if method == 'sendMessage':
                    notices.append(payload)
                    return {'message_id': 100 + len(notices)}
                return True
            def send(chat, text):
                sent.append((chat, text))
                return {'message_id': 200 + len(sent)}
            telegram = SimpleNamespace(send=send, call=telegram_call)
            bot.handle(db, telegram, 42, {"update_id": 1, "message": {
                "chat": {"type": "private", "id": 17}, "from": {"id": 17}, "text": "competitor.ru",
            }})
            self.assertEqual(len(sent), 0)
            message = {"update_id": 2, "message": {"chat": {"type": "private", "id": 42},
                       "from": {"id": 42}, "text": "https://competitor.ru 2026-05-01 2026-10-31"}}
            with patch("bot.datetime") as clock:
                clock.now.return_value = datetime(2026, 11, 17)
                bot.handle(db, telegram, 42, message)
                bot.handle(db, telegram, 42, message)
            self.assertEqual(len(sent), 0)
            self.assertEqual(len(notices), 1)
            self.assertIn('competitor.ru', notices[0]['text'])
            self.assertIn('В очереди', notices[0]['text'])

            evidence_capture = []
            trial_calls = []
            google_calls = []
            google = report.GoogleDocs(Path(folder) / "google.json")
            google.token_path.write_text('{"client_id":"a","client_secret":"b","refresh_token":"c"}')
            google.token_path.chmod(0o600)
            static_doc = {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": "\n"}}]}}]},
                          "revisionId": "initial"}
            google_state = {"files": [], "doc": static_doc}

            def treg_request(service, url, *, payload, headers, **_):
                trial_calls.append((service, url, payload, headers))
                if service == "Яндекс":
                    xml = '<root><doc><url>https://competitor.ru/tariffs</url><title>Тарифы 📈</title><passage>Цены</passage></doc></root>'
                    return {"rawData": base64.b64encode(xml.encode()).decode()}, {}
                self.assertGreater(float(headers["X-Treg-Route-Max-Cost"]), 0)
                if url.endswith("treg.web.extract"):
                    body = {"output": {"markdown": "Запуск 2026-08-10. Работаем в России. [VK](https://vk.com/competitor) [Telegram](https://t.me/competitor)"}}
                elif url.endswith("treg.web.search"):
                    if "site:t.me" in payload["q"]:
                        rows = {"url": "https://t.me/competitor/23", "snippet": "Публикация в канале"}
                    elif "site:vk.com" in payload["q"]:
                        rows = {"url": "https://vk.com/competitor", "snippet": "Сообщество"}
                    else:
                        rows = {"url": "https://competitor.ru/launch", "title": "Запуск 2026-08-10"}
                    body = {"output": {"results": [rows]}}
                elif "ranked_keywords" in url:
                    rows = [{"keyword_data": {"keyword": "тарифы", "keyword_info": {"search_volume": 10}},
                             "ranked_serp_element": {"serp_item": {"url": "https://competitor.ru/tariffs", "rank_group": 4}}}]
                    body = {"status_code": 20000, "tasks": [{"status_code": 20000, "result": [{"items": rows}]}]}
                elif "backlinks" in url:
                    rows = [{"url_from": "https://media.ru/article", "url_to": "https://competitor.ru", "first_seen": "2026-08-10"}]
                    body = {"status_code": 20000, "tasks": [{"status_code": 20000, "result": [{"items": rows}]}]}
                else:
                    rows = [{"year": 2026, "month": 8, "metrics": {"organic": {"etv": 12}}}]
                    body = {"status_code": 20000, "tasks": [{"status_code": 20000, "result": [{"items": rows}]}]}
                return body, {"X-Treg-Cost-Micro": "1000", "X-Treg-Call-Id": "req"}

            def codex_call(command, *, input, env, **_):
                self.assertIn("--ignore-user-config", command)
                self.assertNotIn("TELEGRAM_BOT_TOKEN", env)
                self.assertNotIn("TREG_TOKEN", env)
                self.assertNotIn("YANDEX_API_KEY", env)
                evidence = json.loads(input)
                if 'candidates' in evidence:
                    candidates = evidence['candidates']
                    selected = [r['id'] for r in candidates if r['tool'] == 'extract'][:6]
                    if evidence['round'] == 0:
                        selected = [r['id'] for r in candidates if r['tool'] == 'extract' and r['channel'] in {'VK', 'Telegram'}][:3]
                        selected += [next(r['id'] for r in candidates if r['tool'] == 'search' and r['channel'] == channel) for channel in ['Сайт', 'Реклама', 'Медиа и ссылки']]
                    value = {'actions': selected, 'gaps': [], 'stop': not selected}
                    Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(value))
                    return SimpleNamespace(returncode=0)
                evidence_capture.append(evidence)
                self.assertEqual({row["channel"] for row in evidence["sources"]}, {
                    "Сайт", "Реклама", "Медиа и ссылки", "VK", "Telegram"})
                self.assertEqual(evidence['identity']['markets'][0]['value'], 'RU')
                self.assertEqual(evidence['research_plan']['scope'], 'single_competitor_no_owner_profile')
                self.assertTrue(any('dataforseo_region_unsupported:RU' in row.get('status', '')
                                    for row in evidence['coverage']))
                analysis = {key: [] for key in report.SECTIONS}
                ref = next(row["id"] for row in evidence["sources"] if row["channel"] == "Сайт")
                quote = 'Запуск 2026-08-10. Работаем в России.'
                analysis['summary'] = [entry(quote, [ref], kind='observation', citations=[{'source': ref, 'quote': quote}],
                                             limitations=['Текущий снимок; дата события не подтверждена.'])]
                analysis['gaps'] = [entry('Бюджет размещений неизвестен.', limitations=['Нет доступа к кабинету.'])]
                analysis['reader'] = reader()
                Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(analysis))
                return SimpleNamespace(returncode=0)

            google_request = GoogleProtocol()
            ready = threading.Event()
            with (patch("visuals.capture", side_effect=__import__("visuals").CaptureGap("offline_protocol_no_page_network")),
                  patch("research.request", side_effect=treg_request),
                  patch("bot.LOG.warning", side_effect=lambda *_: traceback.print_exc()),
                  patch("report.request", side_effect=google_request),
                  patch("google_rich.fetch_google_image", side_effect=google_request.fetch_image),
                  patch("report.subprocess.run", side_effect=codex_call),
                  patch("report.shutil.which", return_value="/usr/bin/codex"),
                  patch.dict(os.environ, {"YANDEX_API_KEY": "dummy", "YANDEX_FOLDER_ID": "folder",
                                          "TELEGRAM_BOT_TOKEN": "secret", "TREG_TOKEN": "secret",
                                          "REA_PILOT_BUDGET_APPROVED": "yes", "REA_PILOT_APPROVAL_ID": "fixture-only",
                                          "REA_COST_REVIEWED": "yes", "REA_PILOT_BUDGET_USD": "2",
                                          "TREG_BUDGET_USD": "0.75", "REA_CODEX_ALLOWANCE_USD": "1",
                                          "REA_YANDEX_ALLOWANCE_USD": "0.25",
                                          "REA_YANDEX_REQUEST_RESERVE_USD": "0.05",
                                          "REA_CODEX_POLICY_ID": "offline-per-call", "REA_CODEX_MAX_CALLS": "5",
                                          "REA_CODEX_UNKNOWN_ACTUAL_ACK": "reserve_is_not_price",
                                          "REA_CODEX_CALL_RESERVE_USD": "0.2"})):
                thread = threading.Thread(target=bot.worker, args=(path, telegram, google, "treg", 750_000, ready))
                thread.start()
                try:
                    for _ in range(100):
                        row = db.execute("SELECT * FROM jobs").fetchone()
                        if row['status'] == 'paused':
                            decisions.notify_pending(Store(db), telegram, 42)
                            decision = db.execute("SELECT * FROM decisions WHERE state='pending'").fetchone()
                            if decision and notices:
                                delivery = Store(db).checkpoint(row['id'], 'decision.delivery.v1:' + decision['id'])
                                if delivery and delivery.get('message_id'):
                                    bot.handle(db, telegram, 42, {'callback_query': {'id': 'offline-callback', 'from': {'id': 42},
                                        'message': {'chat': {'type': 'private', 'id': 42}, 'message_id': delivery['message_id']},
                                        'data': f"q5:{decision['id']}:{decision['revision']}:f"}})
                        if row["status"] in {"done", "failed"}:
                            break
                        time.sleep(.02)
                    self.assertEqual(row["status"], "done", row["error"])
                    self.assertEqual(row["doc_id"], "fixtureDoc")
                    self.assertIn("https://docs.google.com/document/d/fixtureDoc/edit", sent[-1][1])
                    self.assertTrue(any(payload.get("url") == "https://t.me/s/competitor"
                                        for _, _, payload, _ in trial_calls if isinstance(payload, dict)))
                    self.assertEqual(sum(service == "Яндекс" for service, *_ in trial_calls), 0)

                    document = json.loads(row['document'])
                    self.assertEqual(document['schema'], 'rich.report.v1')
                    self.assertIn('Главные выводы и решения', document['manifest']['paragraphs'])
                    self.assertTrue(any('Альтернативное объяснение:' in p for p in document['manifest']['paragraphs']))
                    self.assertTrue(document['manifest']['tables'])
                    self.assertTrue(document['manifest']['links'])
                    google.publish_rich(Store(db), row['id'], document, lambda _: None)
                    self.assertEqual(google_request.uploads, 1)
                    self.assertEqual(google_request.shares, 1)
                    self.assertTrue(Store(db).checkpoint(row['id'], 'publication.sharing.v1'))
                finally:
                    ready.set()
                    thread.join(timeout=4)
                    db.close()
            self.assertTrue(evidence_capture)

    def test_validations_and_budget(self):
        today = date(2026, 11, 17)
        self.assertEqual(research.parse_target("конкурент.рф", today).start, "2026-05-17")
        for url in ("http://127.0.0.1", "https://host.internal", "https://user:pw@domain.ru",
                    "https://domain.ru:999", "https://t.me/abc", "domain.ru 2026-12-01 2026-12-02"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                research.parse_target(url, today)
        task = research.Research(research.parse_target("competitor.ru", today), today.isoformat(), 10_000, "dummy")
        with patch("research.request", side_effect=APIError("treg")) as send:
            with self.assertRaises(APIError):
                task.treg("treg.web.search", {"q": "something"}, 12_000)
            with self.assertRaisesRegex(ValueError, "лимит"):
                task.treg("treg.web.search", {"q": "something"}, 12_000)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs["headers"]["X-Treg-Route-Max-Cost"], "0.010000")
        evidence = {"sources": [{"id": "S001"}], "target": {"start": "2026-05-01", "end": "2026-10-01"}}
        output = {key: [] for key in report.SECTIONS}
        output["summary"] = [{"text": "Проверка", "sources": ["S002"], "date": ""}]
        output["gaps"] = [{"text": "Пробел", "sources": [], "date": ""}]
        with self.assertRaisesRegex(ValueError, "отсутствующий"):
            report.validate(output, evidence)
        output["summary"][0]["sources"] = ["S001"]
        output["timeline"] = [{"text": "Событие", "sources": ["S001"], "date": "2026-12-01"}]
        with self.assertRaisesRegex(ValueError, "выходит"):
            report.validate(output, evidence)


if __name__ == "__main__":
    unittest.main(verbosity=2)
