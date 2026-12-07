"""Generate explicitly SYNTHETIC local report QA. No account/network/model calls."""
import argparse
import json
import sys
from pathlib import Path

from durable import Store, connect
import visuals
import rich_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='data/stage6-demo')
    args = parser.parse_args()
    output = Path(args.output).resolve(); output.mkdir(parents=True, exist_ok=True, mode=0o700)
    sys.path.insert(0, str(Path(__file__).parent / 'tests'))
    import rich_fixtures as fixture
    job = 'f'*32
    store = Store(connect(output / 'fixture.db'))
    try:
        with store.db:
            store.db.execute("INSERT OR IGNORE INTO jobs(id,update_id,chat,target,status) VALUES(?,1,42,'{}','queued')", (job,))
        evidence = fixture.seed(store, job)
        evidence = visuals.collect(store, job, evidence,
                    capture_fn=lambda url: visuals.capture(fixture_html=fixture.HTML.replace('Пример продуктовой страницы',
                        'Пример публикации Telegram' if 't.me' in url else 'Пример новости о запуске' if 'launch' in url else 'Пример продуктовой страницы')))
        captured = [i for i in evidence['visuals']['items'] if i['status'] == 'captured']
        if not captured: raise RuntimeError('Real fixture Chromium capture failed; run visuals.py doctor outside restricted host sandbox')
        analyzed = fixture.analysis(evidence)
        payload = rich_report.render(store, job, analyzed, evidence)
        (output / 'SYNTHETIC-FIXTURE.docx').write_bytes(store.read_artifact(job, payload['artifact'])['content'])
        (output / 'manifest.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        (output / 'evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        print(json.dumps({'fixture': True, 'docx': str(output/'SYNTHETIC-FIXTURE.docx'), 'captured': len(captured),
                          'charts': sum(b['kind'] == 'chart' for b in rich_report.blocks_for(analyzed, evidence)[1]),
                          'network_requests': sum(i['requests'] for i in captured)}, ensure_ascii=False))
    finally: store.db.close()


if __name__ == '__main__': main()
