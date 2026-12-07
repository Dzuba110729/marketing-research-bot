import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date
from pathlib import Path

from http_api import APIError, request
from configuration import require_paid, google_token_status
from report_policy import SECTIONS as REVIEW_SECTIONS, VERSION as POLICY_VERSION, excerpt

ROOT = Path(__file__).resolve().parent
SKILL = ROOT / ".agents/skills/rea-growth-ru/SKILL.md"
SECTIONS = {
    "summary": "Главные выводы",
    "timeline": "Хронология",
    "site": "Сайт и путь клиента",
    "search": "SEO и Яндекс",
    "growth": "Динамика и запуски",
    "ads": "Реклама и партнёрства",
    "links": "Обратные ссылки",
    "vk": "VK",
    "telegram": "Telegram",
    **REVIEW_SECTIONS,
    "hypotheses": "Гипотезы о росте",
    "experiments": "Тактики конкурента для проверки",
    "gaps": "Ограничения данных",
}

ENTRY = {
    "type": "object", "additionalProperties": False,
    "required": ["text", "sources", "date"],
    "properties": {
        "text": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "string"}},
        "date": {"type": "string"},
    },
}
SCHEMA = {
    "type": "object", "additionalProperties": False, "required": list(SECTIONS),
    "properties": {key: {"type": "array", "items": ENTRY} for key in SECTIONS},
}


# Facts may be literal or explicitly attributed renderings with checked grounding.
from copy import deepcopy
QUALITY_ENTRY = deepcopy(ENTRY)
QUALITY_ENTRY['required'] += ['claim_type', 'citations', 'confidence', 'rationale', 'alternative', 'limitations']
QUALITY_ENTRY['properties'].update({
    'claim_type': {'type': 'string', 'enum': ['observation', 'event', 'estimate', 'hypothesis', 'limitation']},
    'citations': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
        'required': ['source', 'quote'], 'properties': {'source': {'type': 'string'}, 'quote': {'type': 'string'}}}},
    'confidence': {'type': 'string', 'enum': ['low', 'medium', 'not_applicable']},
    'rationale': {'type': 'string'}, 'alternative': {'type': 'string'},
    'limitations': {'type': 'array', 'items': {'type': 'string'}}})
QUALITY_ENTRY['required'].append('attribution')
QUALITY_ENTRY['properties']['attribution'] = {'type': 'object', 'additionalProperties': False,
    'required': ['mode', 'language', 'qualifiers'], 'properties': {
        'mode': {'type': 'string', 'enum': ['translation', 'paraphrase']},
        'language': {'type': 'string'}, 'qualifiers': {'type': 'array', 'items': {'type': 'object',
            'additionalProperties': False, 'required': ['quote', 'rendering'],
            'properties': {'quote': {'type': 'string'}, 'rendering': {'type': 'string'}}}}}}
QUALITY_ENTRY['properties']['attribution'] = {'anyOf': [{'type': 'null'}, QUALITY_ENTRY['properties']['attribution']]}
QUALITY_SCHEMA = deepcopy(SCHEMA)
QUALITY_SCHEMA['properties'] = {k: {'type': 'array', 'items': QUALITY_ENTRY} for k in SECTIONS}
from reader_report import SCHEMA as READER_SCHEMA, VERSION as READER_VERSION, INSTRUCTIONS as READER_INSTRUCTIONS
QUALITY_SCHEMA['required'].append('reader')
QUALITY_SCHEMA['properties']['reader'] = READER_SCHEMA


def validate(analysis, evidence, *, require_reader=False):
    if evidence.get('collection_schema') == 'collection.adaptive.v2':
        from quality import review_analysis
        return review_analysis(analysis, evidence, require_reader=require_reader)
    known = {source["id"] for source in evidence["sources"]}
    if not isinstance(analysis, dict) or set(analysis) != set(SECTIONS):
        raise ValueError("Codex вернул отчёт с неполной структурой.")
    if not analysis["summary"] or not analysis["gaps"]:
        raise ValueError("Codex не заполнил выводы или ограничения.")
    for section, entries in analysis.items():
        if not isinstance(entries, list) or len(entries) > 30:
            raise ValueError("Некорректный раздел отчёта.")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != set(ENTRY["required"]):
                raise ValueError("Некорректная запись в отчёте.")
            text, refs, when = entry["text"], entry["sources"], entry["date"]
            if not isinstance(text, str) or not text.strip() or len(text) > 1800:
                raise ValueError("Некорректный текст записи.")
            if not isinstance(refs, list) or not all(isinstance(ref, str) and ref in known for ref in refs):
                raise ValueError("Codex сослался на отсутствующий источник.")
            if section != "gaps" and not refs:
                raise ValueError("Вывод без ссылки на источник.")
            if not isinstance(when, str):
                raise ValueError("Некорректная дата в отчёте.")
            if section == "timeline":
                if not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", when):
                    raise ValueError("Хронология содержит событие без даты.")
                first = date.fromisoformat(when if len(when) == 10 else when + "-01")
                start = date.fromisoformat(evidence["target"]["start"])
                end = date.fromisoformat(evidence["target"]["end"])
                fits_period = start <= first <= end if len(when) == 10 else start.strftime("%Y-%m") <= when <= end.strftime("%Y-%m")
                if not fits_period:
                    raise ValueError("Событие выходит за период отчёта.")
    analysis["timeline"].sort(key=lambda entry: entry["date"])
    return analysis


def codex_command(codex, workspace, schema, result):
    """Shared by actual analysis and the non-inference CLI compatibility probe."""
    command = [
        codex, "-a", "never", "exec", "--ignore-user-config", "--ignore-rules",
        "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never",
        "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "apps",
        "--disable", "plugins", "--disable", "hooks", "--disable", "browser_use",
        "--disable", "computer_use", "--disable", "js_repl", "--disable", "artifact",
        "--enable", "skip_host_skill_discovery", "--disable", "browser_use_external",
        "--disable", "skill_mcp_dependency_install",
        "-c", 'web_search="disabled"', "-C", str(workspace),
        "--output-schema", str(schema), "--output-last-message", str(result),
    ]
    if os.getenv("CODEX_MODEL"):
        command.extend(["--model", os.environ["CODEX_MODEL"]])
    if os.getenv('REA_CODEX_BILLING_MODE') == 'chatgpt_subscription':
        command.extend(['-c', 'forced_login_method="chatgpt"', '-c', 'model_provider="openai"'])
    return command


def compact_evidence(evidence, input_bytes=160_000, instructions_bytes=0):
    """Bound model context; complete captures remain in immutable artifacts."""
    selected = evidence['sources'] if len(evidence['sources']) <= 60 else evidence['sources'][:20] + evidence['sources'][-40:]
    if len(evidence['sources']) > 60:
        counts = [s for s in evidence['sources'] if s.get('wordstat')][:20]
        keep = {s['id'] for s in counts}
        others = [s for s in evidence['sources'] if s['id'] not in keep]
        room = 60 - len(keep)
        keep.update(s['id'] for s in others[:min(20, room)])
        keep.update(s['id'] for s in others[-max(0, room - min(20, room)):] if room > 20)
        selected = [s for s in evidence['sources'] if s['id'] in keep]
    ids = {r['id'] for r in selected}
    value = {**{k: v for k, v in evidence.items() if k not in {'sources', 'adaptive_state', 'evidence_metadata'}},
            'evidence_metadata': {k: v for k, v in evidence.get('evidence_metadata', {}).items() if k in ids},
            'context_limitations': 'At most 60 excerpt cards; retained Wordstat series prioritized, then first/latest other sources. Omitted raw captures remain in ledger. No exhaustive synthesis claimed.',
            'sources': [{k: v for k, v in row.items() if k != 'document'} |
                        {'text': excerpt(row.get('text', ''), 1600)} for row in selected]}
    from model_context import fit_context
    return fit_context(value, input_bytes, instructions_bytes)


def _codex_raw(schema_value, instructions, evidence, on_result=None, policy=None, *, execution_timeout=None):
    require_paid("Codex")
    codex = shutil.which(os.getenv("CODEX_BIN", "codex"))
    if not codex:
        raise ValueError("Codex CLI не найден.")
    data = json.dumps(evidence, ensure_ascii=False)
    if policy and len(data.encode()) + len(instructions.encode()) > policy.input_bytes:
        raise ValueError('Пакет Codex превышает per-call input_bytes.')
    timeout = policy.timeout_seconds if policy else 360
    if execution_timeout is not None:
        from configuration import analysis_timeout
        allowed = analysis_timeout(policy)
        if execution_timeout != allowed:
            raise ValueError('Execution timeout differs from configured final-analysis limit.')
        timeout = allowed
    allowed_env = (
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR",
        "CODEX_HOME", "OPENAI_API_KEY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    )
    env = {key: os.environ[key] for key in allowed_env if key in os.environ}
    if os.getenv('REA_CODEX_BILLING_MODE') == 'chatgpt_subscription':
        env.pop('OPENAI_API_KEY', None)
        auth = subprocess.run([codex, 'login', 'status'], capture_output=True, text=True,
                              timeout=10, check=False, env=env)
        if auth.returncode or 'logged in using chatgpt' not in (auth.stdout + auth.stderr).lower():
            raise ValueError('Подписка Codex требует входа через ChatGPT; API fallback запрещён.')
    with tempfile.TemporaryDirectory(prefix="rea-codex-") as folder:
        workspace = Path(folder)
        schema = workspace / "schema.json"
        schema.write_text(json.dumps(schema_value), encoding="utf-8")
        result = workspace / "result.json"
        command = codex_command(codex, workspace, schema, result)

        def capture():
            if not result.is_file():
                return
            # Output is untrusted too. Retain an explicit truncated prefix on
            # overflow, never decode/execute an unbounded model action stream.
            limit = policy.output_bytes if policy else 5_000_000
            with result.open('rb') as stream:
                raw = stream.read(limit + 1)
            if on_result:
                on_result(raw.decode('utf-8', errors='replace'))
            if len(raw) > limit:
                raise ValueError('Codex output_bytes exceeded; retained prefix is truncated.')
            return raw.decode('utf-8')

        try:
            # Avoid unbounded subprocess stdout/stderr in memory. Neither log
            # contains evidence handed to downstream tools or executable code.
            with tempfile.TemporaryFile() as log:
                completed = subprocess.run(
                    [*command, instructions], input=data, text=True, stdout=log, stderr=log,
                    timeout=timeout, check=False, env=env)
        except (subprocess.TimeoutExpired, OSError):
            capture()
            raise ValueError('Codex не завершил анализ. Проверьте сеть и вход в Codex.') from None
        raw = capture()
        if completed.returncode or raw is None:
            raise ValueError('Codex не собрал результат. Проверьте CLI, авторизацию и лимиты.')
        return raw


def _save_model_output(session, key, text, limit=5_000_000):
    from durable import digest
    session.store.artifact(session.job, 'model-output:' + key + ':' + digest(text), text,
                           kind='model-output', metadata={'capture_limit_bytes': limit,
                           'truncated_prefix': len(text.encode('utf-8')) > limit})


def structured_plan(context, session):
    """The model selects identifiers only; Python owns every executable payload."""
    from adaptive import PLANNER_SCHEMA, PLANNER_INSTRUCTIONS
    from configuration import model_call_policy
    from durable import digest
    policy = model_call_policy(session.budget)
    if len(json.dumps(context, ensure_ascii=False).encode()) + len(PLANNER_INSTRUCTIONS.encode()) > policy.input_bytes:
        raise ValueError('Planner input_bytes exceeded.')
    payload = {'context': digest(context), 'schema': digest(PLANNER_SCHEMA),
               'prompt': digest(PLANNER_INSTRUCTIONS), 'model': os.getenv('CODEX_MODEL', '')}
    def invoke(key):
        return {'text': _codex_raw(PLANNER_SCHEMA, PLANNER_INSTRUCTIONS, context,
                    lambda text: _save_model_output(session, key, text, policy.output_bytes), policy)}
    raw = session.run_model('adaptive.plan.v2', payload, invoke)['text']
    return json.loads(raw)


def _analysis_instructions(quality=True):
    skill = SKILL.read_text(encoding="utf-8")
    instructions = (
        "Составь подробный отчёт на русском по правилам навыка ниже. Используй только пакет "
        "данных, полученный через stdin. Никаких вызовов инструментов. Разделы: "
        + "; ".join(f"{key} = {label}" for key, label in SECTIONS.items())
        + ". Каждая запись содержит text, sources (строки S001 и т. п.) и date "
        "(ГГГГ-ММ-ДД или ГГГГ-ММ только для timeline, иначе пустая строка). "
        "Во всех разделах, кроме gaps, каждая запись требует хотя бы один ID источника. "
        "В text используй обычный текст без разметки и без повторения ID. "
        "При отсутствии свидетельств оставь массив раздела пустым и опиши пробел в gaps. "
        "В summary давай только подтверждённые находки. Профиля бизнеса владельца нет: "
        "применимость проверок описывай условно, без придуманных вводных и бюджетов. "
        "identity и research_plan содержат определения и происхождение. Кандидат не является официальным аккаунтом; "
        "язык, адрес и рынок различаются. current_observation не подтверждает историческое событие. "
        "Учитывай уровень надёжности карточек и не утверждай, что охват исчерпывающий.\n\n"
        + skill
    )
    if quality:
        instructions += (
            '\nДля v2 каждая запись дополнительно содержит claim_type, citations [{source,quote}], '
            'confidence, rationale, alternative, limitations (непустой массив). '
            'Факты observation/event/estimate: точный фрагмент ИЛИ русский атрибутированный перевод/пересказ. '
            'Для буквального фрагмента, гипотезы или пробела attribution=null. Для пересказа добавь attribution {mode:translation|paraphrase,language:код исходного языка,qualifiers:[{quote,rendering}]}. '
            'Ровно одна точная citations.quote минимум 12 символов из sources.text. Сохрани ВСЕ числа/ISO даты, валюты, единицы, направление. '
            'Каждую оговорку may/only/from/per/if/annually/estimated/не/при и т.п. явно сопоставь quote -> rendering, присутствующему в text. '
            'Это атрибутированное заявление источника, семантическая эквивалентность не доказана автоматически. '
            'observation — текущий оригинал, estimate — оценка поставщика; confidence=not_applicable. '
            'event только в timeline: подтверждённая издателем дата публикации в метаданных оригинала и дата в цитате (ISO или полная русская дата), в периоде. '
            'Иначе дата пустая. Сниппеты не доказывают содержание/события. '
            'Причинные объяснения и выводы о механизмах — hypothesis вне summary/timeline, confidence=low или medium; '
            'обоснование и альтернативное объяснение минимум 20 символов. medium требует оригинала и двух доменов. '
            'В gaps claim_type=limitation, пустые sources/citations/date, confidence=not_applicable. '
            'limitations указывают происхождение, официальность, непроверенную семантику и пробелы. '
            'Если свидетельств недостаточно, оставь раздел пустым; не выдумывай факты.')
        instructions += (
            '\nПроверка перед выдачей: если text не совпадает с citations.quote буквально, '
            'attribution ОБЯЗАТЕЛЬНО объект, даже для русского источника: mode=paraphrase, language=ru. '
            'Не вставляй дату захвата в text: она выводится отдельно возле источника. '
            'Не повторяй цитату внутри пересказа: каждое число должно встречаться столько же раз, сколько в цитате. '
            'Для каждого ID в sources нужна своя citations.quote; для факта-пересказа оставь ровно один ID и одну цитату. '
            'Пример: quote="9 239 subscribers", text="Страница канала показывала 9 239 подписчиков.", '
            'attribution={mode:translation,language:en,qualifiers:[]}. '
            'Пример: quote="3 курса по цене двух", text="На странице заявлено предложение 3 курсов по цене двух.", '
            'attribution={mode:paraphrase,language:ru,qualifiers:[]}. '
            'Гипотезы со ссылками на несколько карточек также должны содержать точные цитаты для КАЖДОГО ID.')
        instructions += READER_INSTRUCTIONS
    return instructions


def _analyze_raw(evidence, on_result=None):
    require_paid('Codex')
    if not evidence['sources']:
        raise ValueError('Источники не вернули открытых материалов. Проверьте домен и доступ к treg.')
    instructions = _analysis_instructions(evidence.get('collection_schema') == 'collection.adaptive.v2')
    from configuration import model_call_policy
    adaptive = evidence.get('collection_schema') == 'collection.adaptive.v2'
    policy = model_call_policy() if adaptive else None
    context = (compact_evidence(evidence, policy.input_bytes, len(instructions.encode()))
               if adaptive else evidence)
    if adaptive:
        from configuration import analysis_timeout
        timeout = analysis_timeout(policy)
        if timeout != policy.timeout_seconds:
            return _codex_raw(QUALITY_SCHEMA, instructions, context, on_result, policy,
                              execution_timeout=timeout)
    return _codex_raw(QUALITY_SCHEMA if adaptive else SCHEMA, instructions, context, on_result, policy)


def analyze(evidence, session=None):
    approved = require_paid('Codex')
    if not evidence['sources']:
        raise ValueError('Источники не вернули открытых материалов. Проверьте домен и доступ к treg.')
    if not shutil.which(os.getenv('CODEX_BIN', 'codex')):
        raise ValueError('Codex CLI не найден.')
    skill = SKILL.read_text(encoding='utf-8')
    if session:
        from durable import digest
        prompt_version = 3 if evidence.get('collection_schema') == 'collection.adaptive.v2' else 2 if 'discovery_schema' in evidence else 1
        payload = {'evidence': digest(evidence), 'model': os.getenv('CODEX_MODEL', ''),
                   'skill': digest(skill), 'schema': digest(QUALITY_SCHEMA if prompt_version == 3 else SCHEMA), 'prompt_version': prompt_version,
                   'quality_policy': 'attributed.v2' if prompt_version == 3 else 'legacy',
                   'report_policy': POLICY_VERSION}
        if prompt_version == 3:
            payload['reader_contract'] = READER_VERSION
            payload['instructions'] = digest(_analysis_instructions())
        invoke = lambda key: {'text': _analyze_raw(evidence, lambda text:
            _save_model_output(session, key, text, 150_000 if prompt_version == 3 else 5_000_000))}
        if prompt_version == 3:
            from configuration import model_call_policy, analysis_timeout
            policy = model_call_policy(session.budget)
            timeout = analysis_timeout(policy)
            if timeout != policy.timeout_seconds:
                payload['execution_timeout_seconds'] = timeout
            if len(json.dumps(compact_evidence(evidence, policy.input_bytes, len(_analysis_instructions().encode())), ensure_ascii=False).encode()) + len(_analysis_instructions().encode()) > policy.input_bytes:
                raise ValueError('Analysis input_bytes exceeded before model admission.')
            received = session.run_model('analyze.v3', payload, invoke)
            if received.get('execution', {}).get('complete') is False:
                raise ValueError('Сохранён только незавершённый вывод модели; готового анализа нет.')
            raw = received['text']
        else:
            raw = session.run('Codex', f'analyze.v{prompt_version}', payload, approved.codex_micro, invoke)['text']
    else:
        raw = _analyze_raw(evidence)
    try:
        return validate(json.loads(raw), evidence,
                        require_reader=evidence.get('collection_schema') == 'collection.adaptive.v2')
    except json.JSONDecodeError:
        raise ValueError('Codex вернул некорректный JSON.') from None


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


def clean(text):
    return re.sub(r"[\x00-\x1f\x7f\ue000-\uf8ff\ud800-\udfff]+", " ", text).strip()


def render(analysis, evidence):
    target = evidence["target"]
    title = f"Разбор продвижения · {target['domain']} · {target['start']} — {target['end']}"
    lines = []
    styles = []
    pos = 1
    sources = {row["id"]: row for row in evidence["sources"]}

    def line(text, heading=None, links=()):
        nonlocal pos
        text = clean(text)
        styles.extend((pos + utf16(text[:offset]), pos + utf16(text[:offset + length]), url)
                      for offset, length, url in links)
        length = utf16(text) + 1
        lines.append(text + "\n")
        if heading:
            styles.append((pos, pos + length, heading))
        pos += length

    line(title, "TITLE")
    markets = ', '.join(row['value'] for row in evidence.get('identity', {}).get('markets', [])) or 'не установлен по источникам'
    line(f"Рынки: {markets} · Период: {target['start']} — {target['end']} · Сбор: {evidence['observed']}", "SUBTITLE")
    for section, label in SECTIONS.items():
        line(label, "HEADING_1")
        entries = analysis[section]
        if not entries:
            line("Подтверждённых материалов для этого раздела недостаточно.")
        for entry in entries:
            when = f"{entry['date']} · " if section == "timeline" else ""
            text = when + clean(entry["text"])
            if entry.get('claim_type'):
                labels = {'observation': 'Текущий фрагмент источника', 'event': 'Датированное заявление источника',
                          'estimate': 'Оценка поставщика', 'hypothesis': 'Гипотеза', 'limitation': 'Ограничение'}
                text = labels[entry['claim_type']] + ': ' + text
                if entry['claim_type'] == 'hypothesis':
                    text += f" · Уверенность: {entry['confidence']}. Опора: {entry['rationale']}. Альтернатива: {entry['alternative']}"
                text += ' · ' + '; '.join(entry['limitations'])
            refs = []
            for ref in dict.fromkeys(entry["sources"]):
                marker = f"[{ref}]"
                refs.append((len(text) + 1, len(marker), sources[ref]["url"]))
                text += " " + marker
            line(text, links=refs)

    line("Охват исследования", "HEADING_1")
    for row in evidence["coverage"]:
        line(f"{row['channel']} · {row['scope']} · {row['status']}")

    line("Источники", "HEADING_1")
    for row in sources.values():
        marker = f"[{row['id']}]"
        line(f"{marker} {row['channel']} · {row['kind']} · {row['title']} · Захват: {row.get('observed', 'неизвестен')} · " + evidence.get('evidence_metadata', {}).get(row['id'], {}).get('role', 'принадлежность не проверена'),
             links=[(0, len(marker), row["url"])])

    settled = sum(row.get("cost_micro", 0) for row in evidence["treg_calls"])
    uncertain = sum(row.get("uncertain_micro", 0) for row in evidence["treg_calls"])
    line(f"Списания treg по полученным ответам: ${settled / 1_000_000:.6f}.")
    if uncertain:
        line(f"Лимит запросов treg без подтверждённого списания: ${uncertain / 1_000_000:.6f}.")
    return title, "".join(lines).removesuffix("\n"), styles


class GoogleDocs:
    def __init__(self, token_path):
        self.token_path = Path(token_path)

    def headers(self):
        google_token_status(self.token_path)
        try:
            auth = json.loads(self.token_path.read_text(encoding="utf-8"))
            payload = {key: auth[key] for key in ("client_id", "client_secret", "refresh_token")}
        except (KeyError, ValueError, OSError):
            raise ValueError("Файл Google OAuth отсутствует или повреждён. Повторите auth-google.") from None
        result, _ = request("Google OAuth", "https://oauth2.googleapis.com/token",
                            form={"grant_type": "refresh_token", **payload})
        return {"Authorization": f"Bearer {result['access_token']}"}

    def publish_rich(self, store, job, payload, on_create):
        from google_rich import publish
        return publish(self, store, job, payload, on_create, request)

    def open_or_create(self, headers, job_id, title, allow_create=True, before_create=None):
        from urllib.parse import urlencode

        base = "https://www.googleapis.com/drive/v3/files"
        query = urlencode({
            "q": f"trashed = false and appProperties has {{ key='rea_job_id' and value='{job_id}' }}",
            "fields": "files(id),nextPageToken",
            "pageSize": 2,
        })
        found, _ = request("Google Drive", f"{base}?{query}", headers=headers)
        files = found.get("files") or []
        if len(files) > 1 or found.get("nextPageToken"):
            raise ValueError("В Google Drive найдено несколько документов для одного задания.")
        if files:
            return files[0]["id"]
        if not allow_create:
            from durable import DurablePause
            raise DurablePause('Исход создания Google Документа неизвестен; повтор создания запрещён до сверки Drive.')
        if before_create:
            before_create()
        result, _ = request("Google Drive", base + "?fields=id", payload={
            "name": title, "mimeType": "application/vnd.google-apps.document",
            "appProperties": {"rea_job_id": job_id},
        }, headers=headers)
        return result["id"]

    def publish(self, job_id, title, contents, styles, doc_id=None, on_create=None,
                allow_create=True, before_create=None):
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise ValueError("Неверный ID задания.")
        headers = self.headers()
        doc_id = doc_id or self.open_or_create(headers, job_id, title, allow_create, before_create)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
            raise ValueError("Google вернул неверный ID документа.")
        if on_create:
            on_create(doc_id)

        url = f"https://docs.googleapis.com/v1/documents/{doc_id}"
        doc, _ = request("Google Docs", url, headers=headers)

        def document_text(data):
            return "".join(
                item.get("textRun", {}).get("content", "")
                for node in data.get("body", {}).get("content", [])
                for item in node.get("paragraph", {}).get("elements", [])
            ).removesuffix("\n")

        existing = document_text(doc)
        if existing != contents:
            if existing:
                raise ValueError("Документ уже содержит другой текст. Откройте его перед повторным запуском.")
            batch = [{"insertText": {"location": {"index": 1}, "text": contents}}]
            final_pos = utf16(contents) + 1
            for start, end, style in styles:
                span = {"startIndex": start, "endIndex": min(end, final_pos)}
                if start >= span["endIndex"]:
                    continue
                if style.startswith("https://") or style.startswith("http://"):
                    batch.append({"updateTextStyle": {"range": span,
                                  "textStyle": {"link": {"url": style}}, "fields": "link"}})
                else:
                    batch.append({"updateParagraphStyle": {"range": span,
                                  "paragraphStyle": {"namedStyleType": style}, "fields": "namedStyleType"}})
            payload = {"requests": batch}
            if doc.get("revisionId"):
                payload["writeControl"] = {"requiredRevisionId": doc["revisionId"]}
            request("Google Docs", url + ":batchUpdate", payload=payload, headers=headers)
            doc, _ = request("Google Docs", url, headers=headers)
            if document_text(doc) != contents:
                raise APIError("Google Docs: текст после записи не совпал")
        return f"https://docs.google.com/document/d/{doc_id}/edit"
