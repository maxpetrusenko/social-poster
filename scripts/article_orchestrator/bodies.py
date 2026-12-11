"""Stage bodies. A body takes a StageCtx and returns a dict (or None for plain success).

Result keys: ok (default True), reason, article_hash, exit_code, stderr. Raise NotConfigured when a later
slice has not filled the stage yet. Model stages call ctx.call_model, never a provider directly.
"""
import glob
import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))


class NotConfigured(Exception):
    reason = "not_configured"


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


ARTICLE_RE = re.compile(r"^article(?:-(medium))?-v(\d+)(?:-(packaged))?\.md$")


def current_article(pkg_dir):
    """(file name, sha256) of the file the gate treats as the article, same ranking as latestArticleFile."""
    try:
        names = os.listdir(pkg_dir)
    except OSError:
        return None, ""
    declared = ""
    try:
        with open(os.path.join(pkg_dir, "version.json")) as fh:
            declared = (json.load(fh) or {}).get("articleFile") or ""
    except Exception:
        pass
    parsed = []
    for n in names:
        m = ARTICLE_RE.match(n)
        if m:
            parsed.append((int(m.group(2)) * 10 + (2 if m.group(3) else 0) + (1 if m.group(1) else 0), n))
    if not parsed:
        return None, ""
    name = declared if declared in [n for _, n in parsed] else sorted(parsed, reverse=True)[0][1]
    with open(os.path.join(pkg_dir, name), "rb") as fh:
        return name, sha256_bytes(fh.read())


def read(ctx, rel, default=""):
    try:
        with open(ctx.path(rel)) as fh:
            return fh.read()
    except OSError:
        return default


def write(ctx, rel, text):
    p = ctx.path(rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)
    return p


def fill(template, **vals):
    for k, v in vals.items():
        template = template.replace("{{%s}}" % k, v)
    return template


def prompt_for(ctx):
    rel = ctx.stage.get("prompt")
    with open(os.path.join(HERE, rel)) as fh:
        return fh.read()


def strip_fence(text):
    t = text.strip()
    m = re.match(r"^```[a-zA-Z]*\n(.*)\n```$", t, re.S)
    return (m.group(1) if m else t).rstrip() + "\n"


def source_text(ctx):
    for rel in ("sources/youtube/transcript.md", "sources/supplied-video/youtube/transcript.md"):
        t = read(ctx, rel)
        if t:
            return t
    return ""


# ------------------------------------------------------------- code stages

def pick(ctx):
    argv = ["node", os.path.join(REPO, "scripts/pick-next-playlist-video.mjs")]
    if ctx.runner.shadow or ctx.runner.dry_run:
        argv.append("--no-record")
    rc, out, err = ctx.run(argv, cwd=REPO)
    if rc != 0:
        return {"ok": False, "reason": "picker_exit_%s" % rc, "exit_code": rc, "stderr": err}
    try:
        data = json.loads(out)
    except ValueError:
        return {"ok": False, "reason": "picker_output_not_json", "exit_code": rc, "stderr": err}
    if not data.get("videoId"):
        return {"ok": False, "reason": "no_unprocessed_video", "exit_code": rc, "stderr": err}
    write(ctx, "sources/pick.json", json.dumps(data, indent=2) + "\n")
    return {"exit_code": rc, "stderr": err}


def _node_gate(ctx, extra_args, report_rel):
    argv = ["node", os.path.join(REPO, "scripts/verify-article-package.mjs")] + extra_args + [ctx.pkg]
    rc, out, err = ctx.run(argv, cwd=REPO)
    res = {"exit_code": rc, "stderr": err}
    try:
        report = json.loads(read(ctx, report_rel))
        res["article_hash"] = report.get("articleHash") or ""
    except Exception:
        pass
    if rc != 0:
        res.update(ok=False, reason="gate_failed" if rc == 1 else "gate_error_%s" % rc)
    return res


def pre_review_gate(ctx):
    return _node_gate(ctx, ["--phase", "pre-review"], "evals/pre-review-gate.json")


def package_gate(ctx):
    return _node_gate(ctx, [], "evals/gate-pass.json")


def preview(ctx):
    rc, out, err = ctx.run(["node", os.path.join(REPO, "scripts/export-medium-public-preview.mjs"),
                            "--package", ctx.pkg], cwd=REPO)
    if rc != 0:
        return {"ok": False, "reason": "preview_exit_%s" % rc, "exit_code": rc, "stderr": err}
    return {"exit_code": rc, "stderr": err}


# ------------------------------------------------------------- model stages

def strategy_brief(ctx):
    research = "\n\n".join("--- %s ---\n%s" % (rel, read(ctx, rel))
                           for rel in sorted(os.path.relpath(p, ctx.pkg) for p in glob.glob(ctx.path("research/batch*.json"))))
    prompt = fill(prompt_for(ctx), metadata=read(ctx, "sources/youtube/metadata.json"),
                  source_text=source_text(ctx), research=research)
    res = ctx.call_model("writer", prompt, fake_text=ctx.runner.fake_text("strategy_brief", FAKE_STRATEGY))
    parts = re.split(r"^=== (brief\.yaml|claim-ledger\.yaml) ===\s*$", res.text, flags=re.M)
    docs = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if "brief.yaml" not in docs or "claim-ledger.yaml" not in docs:
        raise_malformed("strategy output lacks the two delimited documents")
    for name, body in docs.items():
        write(ctx, name, body + "\n")
    return {"model": res}


def write_v1(ctx):
    prompt = fill(prompt_for(ctx), brief=read(ctx, "brief.yaml"), claim_ledger=read(ctx, "claim-ledger.yaml"),
                  metadata=read(ctx, "sources/youtube/metadata.json"), source_text=source_text(ctx))
    res = ctx.call_model("writer", prompt, fake_text=ctx.runner.fake_text("write_v1", FAKE_ARTICLE))
    if res.text.lstrip().startswith("BLOCKER:"):
        return {"ok": False, "reason": "writer_blocker: " + res.text.strip()[:200]}
    write(ctx, "article-v1.md", strip_fence(res.text))
    return {"model": res}


def gate_fix(ctx):
    name, _ = current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_to_fix"}
    try:
        report = json.loads(read(ctx, "evals/pre-review-gate.json"))
        failures = "\n".join("- %s: %s" % (c.get("id"), c.get("detail")) for c in report.get("checks", []) if not c.get("ok"))
    except Exception:
        failures = "(gate report unreadable)"
    article = read(ctx, name)
    prompt = fill(prompt_for(ctx), failures=failures or "(none listed)", article=article)
    res = ctx.call_model("writer", prompt, fake_text=ctx.runner.fake_text("gate_fix", fake_fixed(article)))
    n = ctx.runner.gate_fix_runs()
    write(ctx, "evals/gate-fix/%d-before.md" % n, article)
    write(ctx, name, strip_fence(res.text))
    return {"model": res}


def raise_malformed(msg):
    from . import model_call  # local import keeps the module importable standalone
    raise model_call.Malformed(msg)


REAL = {"pick": pick, "pre_review_gate": pre_review_gate, "package_gate": package_gate, "preview": preview,
        "write_v1": write_v1, "strategy_brief": strategy_brief, "gate_fix": gate_fix}
NOT_CONFIGURED = ("intake", "research", "hero_brief", "hero_image", "judge", "revise", "verify_score")


# ------------------------------------------------------------- dry run

FAKE_ARTICLE = ("# A Fake Title For The Dry Run\n\nThe city kept its ledgers in a locked drawer, and the drawer "
                "was the story. Nobody outside the office had seen the numbers move.\n\n"
                + "The practical rule is simple: ask who holds the pen when the figure changes. " * 30 + "\n")
FAKE_STRATEGY = ("=== brief.yaml ===\nreader: operators\nstance: fake thesis for the dry run, not a real stance\n"
                 "outline: [open on the drawer, the turning point, the practical rule]\n=== claim-ledger.yaml ===\n"
                 "- id: c1\n  claim: fake claim for the dry run\n  status: verified\n  support: https://example.invalid/c1\n")


def fake_fixed(article):
    return article.replace("[[FAIL]]", "").replace("—", ",")


def dry_pick(ctx):
    write(ctx, "sources/pick.json", json.dumps({"videoId": "FAKEVIDEO01", "dryRun": True}) + "\n")


def dry_gate(ctx):
    name, h = current_article(ctx.pkg)
    text = read(ctx, name) if name else ""
    ids = ["timestamp_links", "recap_narration", "disclaimer_headings", "em_dash", "label_definition_fragments", "v6_format"]
    bad = (not name) or "[[FAIL]]" in text or "—" in text
    checks = [{"id": i, "ok": not (bad and i == "em_dash"), "detail": "dry-run fake gate"} for i in ids]
    report = {"phase": "pre-review", "ok": not bad, "articleFile": name, "articleHash": h, "dryRun": True,
              "passed": [c["id"] for c in checks if c["ok"]], "failed": [c["id"] for c in checks if not c["ok"]],
              "checks": checks}
    write(ctx, "evals/pre-review-gate.json", json.dumps(report, indent=2) + "\n")
    if bad:
        return {"ok": False, "reason": "gate_failed", "article_hash": h}
    return {"article_hash": h}


def dry_package_gate(ctx):
    name, h = current_article(ctx.pkg)
    write(ctx, "evals/gate-pass.json", json.dumps({"ok": True, "articleFile": name, "articleHash": h, "dryRun": True}) + "\n")


def dry_generic(ctx):
    """Write placeholder outputs so the whole graph runs end to end offline."""
    if ctx.stage["kind"] == "model":
        ctx.call_model(ctx.stage["role"], "dry-run prompt for %s" % ctx.sid, fake_text="dry-run text for %s" % ctx.sid)
    for pat in ctx.stage.get("outputs", []):
        rel = pat.replace("*", "1")
        if ctx.sid == "revise":
            name, _ = current_article(ctx.pkg)
            write(ctx, rel, read(ctx, name) + "\nRevised in dry run.\n")
        else:
            write(ctx, rel, "dry-run placeholder for %s\n" % ctx.sid)
    return {"dry_placeholder": True}


DRY = dict(REAL)
DRY.update({"pick": dry_pick, "pre_review_gate": dry_gate, "package_gate": dry_package_gate,
            "preview": dry_generic})
