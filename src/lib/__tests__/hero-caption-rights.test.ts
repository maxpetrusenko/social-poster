import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { deflateSync } from "node:zlib";
import { createHash } from "node:crypto";
import { afterEach, describe, expect, it } from "vitest";
import {
  HERO_CAPTION_MAX,
  HERO_MIN_HEIGHT,
  HERO_MIN_WIDTH,
  HERO_PROVIDER_ALLOWLIST,
  checkHeroCaptionRights,
  imageSize,
  loadPackage,
  runChecks,
} from "../../../scripts/lib/article-package-gate.mjs";

const GATE = join(process.cwd(), "scripts/verify-article-package.mjs");
const EXPORTER = join(process.cwd(), "scripts/export-medium-public-preview.mjs");
const CAPTION = "A closed ledger and a pen. Image made with AI (Claude and HyperFrames).";
const cleanup: string[] = [];
afterEach(() => {
  while (cleanup.length) rmSync(cleanup.pop() as string, { recursive: true, force: true });
});

function crc32(buf: Buffer) {
  let c = ~0;
  for (const b of buf) {
    c ^= b;
    for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
  }
  return ~c >>> 0;
}
function chunk(tag: string, body: Buffer) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(body.length);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([Buffer.from(tag), body])));
  return Buffer.concat([len, Buffer.from(tag), body, crc]);
}
function png(width: number, height: number) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr.set([8, 2, 0, 0, 0], 8);
  const row = Buffer.concat([Buffer.from([0]), Buffer.alloc(width * 3, 200)]);
  const raw = Buffer.concat(Array.from({ length: height }, () => row));
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk("IHDR", ihdr), chunk("IDAT", deflateSync(raw)), chunk("IEND", Buffer.alloc(0))]);
}
const sha = (b: Buffer) => createHash("sha256").update(b).digest("hex");

type Side = Record<string, unknown>;
function makePackage(opts: { side?: Side; article?: string; image?: Buffer | null } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "hero-gate-"));
  cleanup.push(dir);
  mkdirSync(join(dir, "assets"));
  const image = opts.image === undefined ? png(1600, 900) : opts.image;
  if (image) writeFileSync(join(dir, "assets/hero.png"), image);
  const side: Side = {
    file: "assets/hero.png", provider: "claude_post_media", model: "claude + hyperframes", route: "post-media",
    prompt: "A quiet desk", created_at: "2026-12-11T00:00:00Z", sha256: image ? sha(image) : "0".repeat(64),
    width: 1600, height: 900, caption: CAPTION, ai_generated: true, rights_basis: "ai_generated_by_author_subscription_account", c2pa: false,
    ...opts.side,
  };
  for (const k of Object.keys(side)) if (side[k] === undefined) delete side[k];
  writeFileSync(join(dir, "assets/hero.json"), JSON.stringify(side));
  writeFileSync(join(dir, "article-v1.md"), opts.article ?? `# Title\n\n### Sub\n\n![Alt](assets/hero.png)\n\n*${CAPTION}*\n\nBody text here.\n`);
  return dir;
}
// The gate is plain JS, so its result is a union of "not applicable" and a real result; the tests read the real one.
type HeroCheck = { id: string; ok?: boolean; reasons?: string[]; notApplicable?: boolean; detail?: string; binding?: { imageFile: string | null; imageSha256: string | null; sidecarSha256: string | null } };
const check = (dir: string, options: Record<string, unknown> = {}): HeroCheck => checkHeroCaptionRights(loadPackage(dir), options) as HeroCheck;

describe("hero_caption_rights gate", () => {
  it("passes a complete package", () => {
    const r = check(makePackage());
    expect(r).toMatchObject({ id: "hero_caption_rights", ok: true, reasons: [] });
  });

  it("names its constants and keeps the proven Gemini size valid", () => {
    expect(HERO_MIN_WIDTH).toBeLessThanOrEqual(1376);
    expect(HERO_MIN_HEIGHT).toBeLessThanOrEqual(768);
    expect(HERO_CAPTION_MAX).toBe(200);
    expect(HERO_PROVIDER_ALLOWLIST).toContain("claude_post_media");
  });

  it("reads PNG dimensions from the file, not from the sidecar", () => {
    expect(imageSize(png(321, 123))).toEqual({ width: 321, height: 123 });
    expect(imageSize(Buffer.from("not an image"))).toBeNull();
  });

  const cases: Array<[string, () => string, string]> = [
    ["sidecar_missing", () => { const d = makePackage(); rmSync(join(d, "assets/hero.json")); return d; }, "sidecar_missing"],
    ["sidecar_invalid", () => { const d = makePackage(); writeFileSync(join(d, "assets/hero.json"), "{nope"); return d; }, "sidecar_invalid"],
    ["sidecar_incomplete", () => makePackage({ side: { prompt: undefined } }), "sidecar_incomplete:prompt"],
    ["image_missing", () => makePackage({ image: null }), "image_missing"],
    ["image_path_invalid", () => makePackage({ side: { file: "../hero.png" } }), "image_path_invalid"],
    ["sha256_mismatch", () => makePackage({ side: { sha256: "1".repeat(64) } }), "sha256_mismatch"],
    ["image_unreadable", () => { const b = Buffer.from("plain text, not an image"); return makePackage({ image: b, side: { sha256: sha(b) } }); }, "image_unreadable"],
    ["dimensions_too_small", () => { const b = png(800, 400); return makePackage({ image: b, side: { sha256: sha(b), width: 800, height: 400 } }); }, "dimensions_too_small"],
    ["dimensions_mismatch", () => makePackage({ side: { width: 1920 } }), "dimensions_mismatch"],
    ["provider_not_allowed", () => makePackage({ side: { provider: "stock_photo_site" } }), "provider_not_allowed"],
    ["ai_generated_not_true", () => makePackage({ side: { ai_generated: false } }), "ai_generated_not_true"],
    ["rights_basis_blank", () => makePackage({ side: { rights_basis: "  " } }), "rights_basis_missing"],
    ["c2pa_invalid", () => makePackage({ side: { c2pa: "yes" } }), "c2pa_invalid"],
    ["caption_empty", () => makePackage({ side: { caption: "" } }), "sidecar_incomplete:caption"],
    ["caption_too_long", () => makePackage({ side: { caption: `${"x".repeat(HERO_CAPTION_MAX)} Image made with AI (Claude).` } }), "caption_too_long"],
    ["caption_no_ai_disclosure", () => makePackage({ side: { caption: "A closed ledger and a pen." } }), "caption_no_ai_disclosure"],
    ["caption_negated_without_suffix", () => makePackage({ side: { caption: "This is not AI-generated." } }), "caption_no_ai_disclosure"],
    ["caption_disclosure_for_another_provider", () => makePackage({ side: { caption: "A pen. Image made with AI (Gemini)." } }), "caption_no_ai_disclosure"],
    ["caption_negated_suffix", () => makePackage({ side: { caption: "Title card for this article: A pen. Image not made with AI (Claude and HyperFrames)." } }), "caption_no_ai_disclosure"],
    ["third_party_origin_without_license", () => makePackage({ side: { source_url: "https://example.com/photo.jpg" } }), "third_party_origin_without_license"],
    ["third_party_with_unlisted_license", () => makePackage({ side: { source_url: "https://example.com/p.jpg", license: "all-rights-reserved" } }), "third_party_origin_without_license"],
    ["article_missing_hero_reference", () => makePackage({ article: "# Title\n\nBody only.\n" }), "article_missing_hero_reference"],
    ["article_missing_caption", () => makePackage({ article: "# Title\n\n![Alt](assets/hero.png)\n\nBody, no caption under the image.\n" }), "article_missing_caption"],
  ];
  for (const [name, build, reason] of cases) {
    it(`fails with ${name}`, () => {
      const r = check(build(), { requireHero: true });
      expect(r.ok).toBe(false);
      expect(r.reasons).toContain(reason);
    });
  }

  it("accepts a third-party image only with an allowlisted licence", () => {
    const r = check(makePackage({ side: { source_url: "https://example.com/p.jpg", license: "CC-BY-4.0" } }));
    expect(r.ok).toBe(true);
  });

  it("keeps the old behaviour for a package with no sidecar, no flag and no orchestrator stage log", () => {
    const d = makePackage();
    rmSync(join(d, "assets/hero.json"));
    expect(check(d)).toMatchObject({ notApplicable: true });
    expect(check(d, { requireHero: true }).ok).toBe(false);
    expect(check(d, { requireHero: true }).reasons).toEqual(["sidecar_missing"]);
    const full = runChecks(loadPackage(d), {});
    expect(full.checks.map((c: { id: string }) => c.id)).not.toContain("hero_caption_rights");
    expect(full.skipped.map((s: { id: string }) => s.id)).not.toContain("hero_caption_rights");
  });

  it("runs inside the full gate when a sidecar exists", () => {
    const r = runChecks(loadPackage(makePackage({ side: { ai_generated: false } })), {});
    expect(r.failed).toContain("hero_caption_rights");
  });
});

describe("verify-article-package --phase hero", () => {
  it("exits 0 and writes evals/hero-gate.json bound to the article hash", () => {
    const d = makePackage();
    const out = execFileSync(process.execPath, [GATE, d, "--phase", "hero"], { encoding: "utf8" });
    const report = JSON.parse(out);
    expect(report).toMatchObject({ ok: true, failed: [], reasons: [] });
    const file = JSON.parse(readFileSync(join(d, "evals/hero-gate.json"), "utf8"));
    expect(file).toMatchObject({ phase: "hero", ok: true });
    expect(file.articleHash).toMatch(/^[0-9a-f]{64}$/);
  });

  it("exits 1 with machine-readable reasons when the caption loses its AI disclosure", () => {
    const d = makePackage({ side: { caption: "A closed ledger and a pen." } });
    const res = spawnSync(process.execPath, [GATE, d, "--phase", "hero"], { encoding: "utf8" });
    expect(res.status).toBe(1);
    const report = JSON.parse(res.stdout);
    expect(report.failed).toEqual(["hero_caption_rights"]);
    expect(report.reasons).toContain("caption_no_ai_disclosure");
    expect(JSON.parse(readFileSync(join(d, "evals/hero-gate.json"), "utf8")).ok).toBe(false);
  });

  it("fails a package with no hero at all", () => {
    const d = makePackage();
    rmSync(join(d, "assets/hero.json"));
    const res = spawnSync(process.execPath, [GATE, d, "--phase", "hero"], { encoding: "utf8" });
    expect(res.status).toBe(1);
    expect(JSON.parse(res.stdout).reasons).toEqual(["sidecar_missing"]);
  });
});

describe("preview figcaption", () => {
  function preview(d: string) {
    const site = mkdtempSync(join(tmpdir(), "hero-site-"));
    cleanup.push(site);
    mkdirSync(join(site, "public", "medium"), { recursive: true });
    writeFileSync(join(d, "version.json"), JSON.stringify({ slug: "hero-test", articleFile: "article-v1.md" }));
    writeFileSync(join(d, "workflow.json"), "{}");
    mkdirSync(join(d, "evals"), { recursive: true });
    const hash = sha(readFileSync(join(d, "article-v1.md")));
    const bound = { articleFile: "article-v1.md", articleHash: hash };
    writeFileSync(join(d, "evals/title-v1.json"), JSON.stringify({ ...bound, candidates: Array.from({ length: 10 }, (_, i) => `Candidate ${i + 1}`), selected: { titleScore: 9.3, subtitleScore: 9.2 } }));
    writeFileSync(join(d, "evals/prepublish-v1.json"), JSON.stringify({ ...bound, status: "ready", overallScore: 9.5, blockers: [] }));
    writeFileSync(join(d, "evals/rating-v1.json"), JSON.stringify({ ...bound, score: 9.5, blockers: [] }));
    execFileSync(process.execPath, [EXPORTER, "--package", d, "--site-root", site, "--skip-gate"], { encoding: "utf8" });
    return readFileSync(join(site, "public", "medium", "hero-test", "index.html"), "utf8");
  }

  it("renders figure, img and figcaption from the sidecar and does not repeat the caption paragraph", () => {
    const html = preview(makePackage());
    expect(html).toMatch(/<figure><img src="\/medium\/hero-test\/assets\/hero\.png" alt="Alt"><figcaption[^>]*>A closed ledger and a pen\. Image made with AI \(Claude and HyperFrames\)\.<\/figcaption><\/figure>/);
    expect(html.split("Image made with AI").length - 1).toBe(1);
  });

  it("refuses to emit a figure from a sidecar that fails the hero check", () => {
    const d = makePackage({ side: { caption: "A pen, not AI-generated." } });
    expect(() => preview(d)).toThrow();
  });

  it("keeps the old output when there is no hero sidecar", () => {
    const d = makePackage();
    rmSync(join(d, "assets/hero.json"));
    const html = preview(d);
    expect(html).toContain('<figure><img src="/medium/hero-test/assets/hero.png" alt="Alt"></figure>');
    expect(html).not.toContain("<figcaption");
  });
});

describe("headlines that contain negations are not a disclosure problem", () => {
  for (const headline of ["Do not trust AI agents with your ledger", "Why no one reviews AI output", "A desk with no machine in sight"]) {
    it(`passes the title-card caption for "${headline}"`, () => {
      const caption = `Title card for this article: ${headline}. Image made with AI (Claude and HyperFrames).`;
      const r = check(makePackage({ side: { caption }, article: `# Title\n\n![Alt](assets/hero.png)\n\n*${caption}*\n\nBody.\n` }), { requireHero: true });
      expect(r).toMatchObject({ ok: true, reasons: [] });
    });
  }
});

describe("symlinks and image structure", () => {
  function outsideImage() {
    const outside = mkdtempSync(join(tmpdir(), "hero-outside-"));
    cleanup.push(outside);
    const img = png(1600, 900);
    writeFileSync(join(outside, "secret.png"), img);
    return { outside, img };
  }

  it("rejects assets/hero.png that is a symlink to a file outside the package, even with a matching sha and size", () => {
    const { outside, img } = outsideImage();
    const d = makePackage({ image: img });
    rmSync(join(d, "assets/hero.png"));
    symlinkSync(join(outside, "secret.png"), join(d, "assets/hero.png"));
    const r = check(d, { requireHero: true });
    expect(r.ok).toBe(false);
    expect(r.reasons).toContain("image_symlink");
  });

  it("rejects a symlink to another file inside the package too", () => {
    const d = makePackage();
    writeFileSync(join(d, "assets/other.png"), png(1600, 900));
    rmSync(join(d, "assets/hero.png"));
    symlinkSync(join(d, "assets/other.png"), join(d, "assets/hero.png"));
    expect(check(d, { requireHero: true }).reasons).toContain("image_symlink");
  });

  it("rejects a symlinked sidecar and a symlinked assets directory", () => {
    const { outside, img } = outsideImage();
    const d = makePackage({ image: img });
    writeFileSync(join(outside, "hero.json"), readFileSync(join(d, "assets/hero.json")));
    rmSync(join(d, "assets/hero.json"));
    symlinkSync(join(outside, "hero.json"), join(d, "assets/hero.json"));
    expect(check(d, { requireHero: true }).reasons).toEqual(["sidecar_symlink"]);

    const e = makePackage();
    const real = join(outside, "assets");
    mkdirSync(real);
    for (const f of ["hero.png", "hero.json"]) writeFileSync(join(real, f), readFileSync(join(e, "assets", f)));
    rmSync(join(e, "assets"), { recursive: true });
    symlinkSync(real, join(e, "assets"));
    expect(check(e, { requireHero: true }).reasons).toEqual(["sidecar_symlink"]);
  });

  it("does not trust a forged 24-byte PNG header or a truncated file", () => {
    const forged = Buffer.concat([png(1600, 900).subarray(0, 24)]);
    const a = makePackage({ image: forged, side: { sha256: sha(forged) } });
    expect(check(a, { requireHero: true }).reasons).toContain("image_unreadable");
    const full = png(1600, 900);
    const cut = full.subarray(0, full.length - 20);
    const b = makePackage({ image: cut, side: { sha256: sha(cut) } });
    expect(check(b, { requireHero: true }).reasons).toContain("image_unreadable");
    const bad = Buffer.from(full);
    bad[40] ^= 0xff; // a flipped byte inside the pixel stream fails the CRC
    const c = makePackage({ image: bad, side: { sha256: sha(bad) } });
    expect(check(c, { requireHero: true }).reasons).toContain("image_unreadable");
  });

  it("reads JPEG size only from a well-formed file that ends with EOI", () => {
    const sof = Buffer.from([0xff, 0xc0, 0x00, 0x0b, 0x08, 0x03, 0x84, 0x06, 0x40, 0x01, 0x01, 0x11, 0x00]); // 900 x 1600
    const sos = Buffer.from([0xff, 0xda, 0x00, 0x08, 0x01, 0x01, 0x00, 0x00, 0x3f, 0x00]);
    const ok = Buffer.concat([Buffer.from([0xff, 0xd8]), sof, sos, Buffer.from([1, 2, 3]), Buffer.from([0xff, 0xd9])]);
    expect(imageSize(ok)).toEqual({ width: 1600, height: 900 });
    expect(imageSize(ok.subarray(0, ok.length - 2))).toBeNull();
  });
});

describe("binding and stage log", () => {
  const imageSha = (d: string) => sha(readFileSync(join(d, "assets/hero.png")));
  const logRow = (d: string, row: Record<string, unknown>) => {
    mkdirSync(join(d, "evals"), { recursive: true });
    writeFileSync(join(d, "evals/stage-log.jsonl"), `${JSON.stringify({ stage: "hero_image", status: "ok", provider: "claude_post_media", hero_binding: { image_sha256: imageSha(d) }, ...row })}\n`);
    return join(d, "evals/stage-log.jsonl");
  };

  it("reports the sha256 of the exact image and sidecar bytes it checked", () => {
    const d = makePackage();
    const r = check(d, { requireHero: true });
    expect(r.binding).toEqual({ imageFile: "assets/hero.png", imageSha256: imageSha(d), sidecarSha256: sha(readFileSync(join(d, "assets/hero.json"))) });
  });

  it("writes the binding into evals/hero-gate.json", () => {
    const d = makePackage();
    execFileSync(process.execPath, [GATE, d, "--phase", "hero"], { encoding: "utf8" });
    const file = JSON.parse(readFileSync(join(d, "evals/hero-gate.json"), "utf8"));
    expect(file).toMatchObject({ heroImageFile: "assets/hero.png", heroImageSha256: imageSha(d), heroSidecarSha256: sha(readFileSync(join(d, "assets/hero.json"))) });
  });

  it("passes when the stage log names the same provider and image bytes", () => {
    const d = makePackage();
    expect(check(d, { requireHero: true, stageLog: logRow(d, {}) }).ok).toBe(true);
  });

  it("fails when the stage log has no ok hero_image row, a different provider, or a different image", () => {
    const d = makePackage();
    expect(check(d, { requireHero: true, stageLog: join(d, "evals/none.jsonl") }).reasons).toContain("hero_not_in_stage_log");
    expect(check(d, { requireHero: true, stageLog: logRow(d, { provider: "gemini_antigravity" }) }).reasons).toContain("provider_not_in_stage_log");
    expect(check(d, { requireHero: true, stageLog: logRow(d, { hero_binding: { image_sha256: "2".repeat(64) } }) }).reasons).toContain("image_not_in_stage_log");
  });

  it("the full gate requires a sidecar once the orchestrator stage log has a hero_image row, and not before", () => {
    const d = makePackage();
    rmSync(join(d, "assets/hero.json"));
    expect(check(d)).toMatchObject({ notApplicable: true });
    logRow(d, {});
    const r = check(d);
    expect(r.ok).toBe(false);
    expect(r.reasons).toEqual(["sidecar_missing"]);
    const cli = spawnSync(process.execPath, [GATE, d, "--no-write", "--require-hero"], { encoding: "utf8" });
    expect(JSON.parse(cli.stdout).reasons).toContain("sidecar_missing");
  });
});
