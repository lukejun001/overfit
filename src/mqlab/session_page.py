"""Self-contained local progress page and final report for one research session."""
from __future__ import annotations

import os
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile


def metric(value):
    return f"{value:.2f}" if isinstance(value, (int, float)) else "—"


def render(view, events):
    target = Path(view["dashboard"])
    live = view["state"] in ("running", "ready", "paused", "stopping")
    refresh = '<meta http-equiv="refresh" content="10">' if live else ""
    rows = []
    for event in reversed(events):
        verdict = event.get("verdict", "note")
        title = escape(event.get("title", "Research note" if verdict == "note" else "Round skipped"))
        identity = f' · #{int(event["hypothesis_id"])}' if event.get("hypothesis_id") else ""
        if identity:
            report = Path("intraday") / str(int(event["hypothesis_id"])) / "report.html"
            if (target.parent.parent / report).is_file():
                title = f'<a href="../{report.as_posix()}">{title}</a>'
        round_label = f"Round {event['round']}" if event["round"] else "Start"
        rows.append(f"""<tr><td>{event['time'][11:19]}<br>{round_label}{identity}</td>
            <td><strong>{title}</strong><p>{escape(event['message'])}</p></td>
            <td><b class="{escape(verdict)}">{escape(verdict)}</b></td>
            <td>{metric(event.get('sharpe'))}</td><td>{metric(event.get('deflated_sharpe'))}</td></tr>""")
    counts = view["verdicts"]
    queue = f"{view.get('queued', 0)} queued"
    if view.get("weekly_limit"):
        used = view.get("weekly_used")
        reading = f"{used}% used" if used is not None else "waiting for reading"
        queue += f" · Weekly Codex usage {reading}, pause at {view['weekly_limit']}%"
    cards = "".join(f'<div>{key.capitalize()}<strong>{counts.get(key, 0)}</strong></div>'
                    for key in ("promising", "inconclusive", "negative", "error", "skipped"))
    progress_max = max(1, view["round"] + view["queued"] - int(view["state"] == "running" and view["queued"] > 0))
    html = f"""<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Overfit · {view['id']}</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f6f8;color:#192b3f;font:15px/1.5 system-ui}}
main{{max-width:1150px;margin:auto;padding:36px 5%}}header,section{{display:flex;gap:16px;justify-content:space-between}}
header{{border-bottom:1px solid #cfd8df;padding-bottom:18px;align-items:center}}
header strong{{font-size:23px;letter-spacing:-1px}}h1{{font-size:clamp(24px,3vw,36px);line-height:1.23;max-width:950px}}
small,td:first-child,th,p{{color:#526477}}small{{font-size:13px}}p{{margin:5px 0}}section{{flex-wrap:wrap;margin:24px 0}}
section div{{flex:1;background:white;border:1px solid #dae1e7;border-radius:10px;padding:14px 18px;color:#516173}}
section strong{{display:block;color:#172f45;font-size:26px;font-variant-numeric:tabular-nums}}
progress{{display:block;margin:14px 0;width:100%;height:10px;accent-color:#087863}}
article{{overflow:auto;background:white;border:1px solid #dae1e7;border-radius:10px;margin:12px 0}}
table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{text-align:left;padding:14px;vertical-align:top}}
th{{background:#eaf0f5}}td{{border-top:1px solid #e3e8ef}}td:first-child,th{{white-space:nowrap}}
td:nth-child(2){{width:55%;min-width:235px;overflow-wrap:anywhere}}
b{{color:#365e91;text-transform:capitalize;white-space:nowrap}}b.promising{{color:#087863}}b.negative,b.error{{color:#a33d2e}}
b.inconclusive{{color:#895907}}h2{{font-size:19px}}body{{overflow-wrap:anywhere}}
</style><main><header><strong>Overfit</strong><span>{escape(view['agent'])} · {view['id']} · <b>{view['state']}</b></span></header>
<h1>{escape(view['objective'])}</h1><p>{escape(', '.join(view['universes']))}</p>
<section>{cards}</section><strong>{escape(view['activity'])}</strong>
<progress value="{view['round']}" max="{progress_max if view.get('coder') and view['agent']=='chat' else view['max_ideas']}"></progress>
<small>{queue}<br>Round {view['round']} of {view['max_ideas']} · Started {view['started'][:19].replace('T',' ')} UTC ·
Deadline {view['deadline'][:19].replace('T',' ')} UTC</small>
<h2>Research journal</h2><article><table><thead><tr><th>UTC</th><th>Finding</th><th>Verdict</th>
<th>Test Sharpe</th><th>Deflated Sharpe</th></tr></thead><tbody>{''.join(rows)}</tbody></table></article>
<small>Test Sharpe measures out-of-sample performance after costs. Deflated Sharpe adjusts for repeated trials.
Promising ideas still need independent validation. {'Refreshes every 10 seconds.' if live else ''}</small></main></html>"""
    with NamedTemporaryFile(dir=target.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        tmp.write(html)
    os.replace(tmp.name, target)
