# STRATA UI compatibility check (READ-ONLY).  Run it on Kaggle AFTER the normal restore cells and BEFORE you trust the Windows Chat Manager.
# It only READS: it compares the STRATA web UI installed on Kaggle with the hashes of the verified backup (STRATA terminal 0.1.69) that
# the Windows Chat Manager serves its copy from. It writes nothing, restores nothing, downloads nothing, uses no API key, changes no
# server or gateway, and never looks at GitHub or "releases/latest".
import glob, hashlib, json, os, sys, urllib.request

PINNED_VERSION = "0.1.69"
PINNED = {
    "app.css": "f4c9ae5ae2b4b1d0671ae1f87f0c9ee58244f00a25165ca9c657e087edabd895",
    "app.js": "17afb8fffbdb9cf3448fc3527dc45b0df5c53b7800317f8373f5b49556540ded",
    "chats-ui.js": "d8bfe049896ee6c4c71b3bde67a9187e7b3ce67835c1a80c76f2f9e206ca27e1",
    "chatstore.js": "6392149e16afb151bd7b6e6f9acdc50ffbea44a5e68ec292c59fc48374b82278",
    "components.css": "e4b4895a62193c27bbe9fd8eb651c93bd9f50bf638e073620d47886b2c2c2f8b",
    "experts.js": "fad9e93703139e94e67aaa064dc3ecfeff381a9a6ba87b579e81b5850a37bcc3",
    "favicon.svg": "51a9a37beb1be2c061c7889feb7d129591cf572041bdf759f0d4fc679494b534",
    "fonts/OFL.txt": "c676351bf8576b9aba743cd5eaa8c0e7ee0d51f805d720447b4df4ddb6a2e416",
    "fonts/outfit-latin-ext-wght.woff2": "0f53d1c03b3918d744a843b5039001ee31695ca1e255e3914188df81beb461e9",
    "fonts/outfit-latin-wght.woff2": "6c18d579fd87c3776be068b762cbc83fde3acb543d49eabd3ade842eb987e887",
    "history.js": "3b1fbe3844fc9a2053846df7d2277cf460e73d4db9f65ebf62a02311981668a6",
    "i18n.js": "1f0b21da575ccc6abd0b900ae40dc6a5c08229b4d32b6b070a93cf45215d9624",
    "ime.js": "210a01b61379dcc70a374c55e0a2e41f93219d4f7ed840b49cf4ce7303a838b6",
    "index.html": "266779187e76f4998b2e6b30b903b5bc8d44f1f4df9e0ab472d8e22ea1aed5ec",
    "locales/de.json": "71de0bf7da21932c5b2b656052480b1ff91712866c705dec82e4d65ac4798ea2",
    "locales/en.json": "e30a2a1162ec2fcc609bc4b17271b11fb2c19892cd5ef435c6e0426ff6a84ab1",
    "locales/es.json": "31d7a3a2f4d6014da9087958aeb96bee090f9e2344c2d29628bff4d399bc83e5",
    "locales/fr.json": "c440690294bb41a945bebbf88a92bb09233a2f032b982cd22c9ecb4648c6fcb5",
    "locales/he.json": "19e4e56fe89913f1fb73e2280f3bb44495d70abb6d73e50f0a68b6ed2c4837dd",
    "locales/ja.json": "021f3fc849faeeae50128440a1a52461c0ddc1a4b2ae27553aba4574127f4154",
    "locales/ko.json": "156afd23e1e37ab04329ccd523b54f2dea6e257f197f44e6c3efe098030dffa0",
    "locales/pt.json": "94534744bfb0582dd499aee831757c4b4aaa864e3c3080e54af6a23e1af41aa0",
    "locales/ru.json": "d18c4d04f16c01eb34d6fb0f023b37bbd2e3952e3f043f47ea3694a406be6064",
    "locales/zh.json": "a5cd88c6696bee3a04a00b1f5d0c1c6204df3204a7052a83f5084d4904f2c389",
    "math-adapter.js": "2e369b3f74e6ce4f3cdf7601e936468a1d5c94a1276029c48154e08c23224da6",
    "math.js": "d86da0611a41f81dacc545b3478ab74837c02ee5948aed8c8bdd5ebb047b9bf0",
    "monitor.html": "c7068afa5c5c2896eaad98a00a5073768a4c63817bca0e0b4eb5c1702977cecb",
    "monitor.js": "8902ec46c7a5bc88fc59a0e3a2d523f26d56a2f3a503668e1e0de2bdb52c4362",
    "preview.js": "f5462cfd39e70cd54dd99184fe2febe4fcdb0d4440fff333c1941d7a56ab1d51",
    "sprite.svg": "5a08860b858b8176bcaf7a5de79241b72a0bc0fe60cf1ee14c11bbc74cf1fcf1",
    "tokens.css": "73ad21bfdd4145fae697dec37c2909ecec67d610f96cb2267c29a5526ed13256",
    "vendor/katex/LICENSE": "766ccc1f306c885aa45542a9846bbd0a505b27a0374f146778171c2254ce18e3",
    "vendor/katex/PROVENANCE.json": "9d8448b6303978603cbd1137049b40bcfbad8135067f8ee1c24186695163c55f",
    "vendor/katex/dist/fonts/KaTeX_AMS-Regular.woff2": "0cdd387c9590a1a9f9794560022dbb59654a7d86f187aa0c81495ad42d3a7308",
    "vendor/katex/dist/fonts/KaTeX_Caligraphic-Bold.woff2": "de7701e42cf1f4cf0b766c03fb27977207eee2f4fd5d76fa82188406da43ea4c",
    "vendor/katex/dist/fonts/KaTeX_Caligraphic-Regular.woff2": "5d53e70ad607c2352162dec9e0923fb54ecdafaccbf604cd8dcf7d00facb989b",
    "vendor/katex/dist/fonts/KaTeX_Fraktur-Bold.woff2": "74444efd593c005e3f4573b44524704c0af0a937fe911cca9e94068d0d140d3f",
    "vendor/katex/dist/fonts/KaTeX_Fraktur-Regular.woff2": "51814d270d06ff0255dba0799994fa4d8c84d11f09951d47595f4abb1f3602dc",
    "vendor/katex/dist/fonts/KaTeX_Main-Bold.woff2": "0f60d1b897938ec918c8ce073092411baf9438f6739465693ff18b0f9d20b021",
    "vendor/katex/dist/fonts/KaTeX_Main-BoldItalic.woff2": "99cd42a3c072d918f2f44984a807cf7aa16e13545fd0875fc07c6c65f99e715b",
    "vendor/katex/dist/fonts/KaTeX_Main-Italic.woff2": "97479ca6cce906abc961ecac96faa5f9ca2e61b8e7670d475826bcdee9a7c267",
    "vendor/katex/dist/fonts/KaTeX_Main-Regular.woff2": "c2342cd8b869e01752a9321dc17213fc40d4d04c79688c1d43f2cf316abd7866",
    "vendor/katex/dist/fonts/KaTeX_Math-BoldItalic.woff2": "dc47344dbb6cb5b655c8460d561f4df5f501b90c804ad3c6cec65fe322351ab1",
    "vendor/katex/dist/fonts/KaTeX_Math-Italic.woff2": "7af58c5ec8f132a2ddde9027c6d7814decce4d3b822a11192a42a20e2e973264",
    "vendor/katex/dist/fonts/KaTeX_SansSerif-Bold.woff2": "e99ae51144bf1232efcc1bfe5add36262c6866b0faab24fa75740e1b98577a62",
    "vendor/katex/dist/fonts/KaTeX_SansSerif-Italic.woff2": "00b26ac825e2095056396e0553b8ac26d3f8ad158c3826e28b4c45b385c4714a",
    "vendor/katex/dist/fonts/KaTeX_SansSerif-Regular.woff2": "68e8c73ef42afd3ccec58bf0fba302cce448938e7fc020a5e31f8a952eee1342",
    "vendor/katex/dist/fonts/KaTeX_Script-Regular.woff2": "036d4e95149b69ff9bcc0cd55771efeb25ffa3947293e69acd78d5ac328c684b",
    "vendor/katex/dist/fonts/KaTeX_Size1-Regular.woff2": "6b47c40166b6dbe21a5dfca7718413f2147fd2399be1ba605d8ad39cedf25dfe",
    "vendor/katex/dist/fonts/KaTeX_Size2-Regular.woff2": "d04c54219f9eaec6d4d4fd42dfb28785975a4794d6b2fc71e566b9cd6db842dd",
    "vendor/katex/dist/fonts/KaTeX_Size3-Regular.woff2": "73d591271b1604960cb10bb90fee021670af7297017e0e98480b332d11f51995",
    "vendor/katex/dist/fonts/KaTeX_Size4-Regular.woff2": "a4af7d414440a1c1790825cfb700cf9cf43b0f2c4b04f0ebc523011ad9853ec0",
    "vendor/katex/dist/fonts/KaTeX_Typewriter-Regular.woff2": "71d517d67827787cfabdf186914cc3358eda539e37931941f2b2fd4a21f68c0b",
    "vendor/katex/dist/katex.min.css": "864f909fc1f3da0f140321d0e277ac0a444d8909e072cdbf174bcea93b95c089",
    "vendor/katex/dist/katex.min.js": "103a53763cc033bba8d175bf3f0ba597c3505c9b6747dd3f2c7bc2a6bfcc8ae7",
}   # 55 files: sha256 of every file of serve/web in the verified backup (chatstore.js is the ORIGINAL; Windows serves its own adapter)

ROOT = "/kaggle/temp/strata-home/data/terminal"
cur = os.path.join(ROOT, "current")
if os.path.exists(cur):                       # the folder STRATA actually runs from ("current" is a symlink to the version folder)
    web = os.path.join(os.path.realpath(cur), "serve", "web")
else:
    found = sorted(glob.glob(os.path.join(ROOT, "*", "serve", "web"))); web = found[-1] if found else ""
print("STRATA UI compatibility check  (read-only; pinned:", PINNED_VERSION + ")")
ok = True
if not web or not os.path.isdir(web):
    print("FAIL  no STRATA web folder under", ROOT, "- run the restore cells first (one_click_server_restore.py ...)"); ok = False
else:
    version = os.path.realpath(web).split(os.sep)[-3]
    try: vfile = open(os.path.join(os.path.dirname(os.path.dirname(web)), "VERSION")).read().strip()
    except OSError: vfile = "?"
    print("installed terminal version:", version, "(VERSION file:", vfile + ")|", web, "| installed folders:", sorted(d for d in os.listdir(ROOT)))
    if version != PINNED_VERSION:
        print("DIFFERENT  installed version %s is not the pinned %s: do NOT use the Windows UI copy with it until it is reviewed." % (version, PINNED_VERSION)); ok = False
    have = {}
    for dp, _dn, fn in os.walk(web):
        for f in fn:
            p = os.path.join(dp, f); have[os.path.relpath(p, web).replace(os.sep, "/")] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    missing = sorted(set(PINNED) - set(have)); extra = sorted(set(have) - set(PINNED)); changed = sorted(k for k in PINNED if k in have and have[k] != PINNED[k])
    print("files: pinned %d | found %d | identical %d | changed %d | missing %d | extra %d" % (len(PINNED), len(have), len(PINNED) - len(changed) - len(missing), len(changed), len(missing), len(extra)))
    for label, items in (("changed", changed), ("missing", missing), ("extra", extra)):
        for k in items[:12]: print("   ", label, k)
    if changed or missing or extra:
        ok = False; print("DIFFERENT  the installed UI is not byte-identical to the verified backup.")
def get(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as r: return json.loads(r.read().decode())
    except Exception as e: return {"error": type(e).__name__}
h = get("http://127.0.0.1:8080/health"); g = get("http://127.0.0.1:8090/gateway/health")
print("STRATA  /health         :", {k: h.get(k) for k in ("status", "model", "max_context", "loaded", "service", "error")})
print("gateway /gateway/health :", {k: g.get(k) for k in ("status", "service", "version", "tools", "error")})
if h.get("status") != "ok" or h.get("loaded") is not True: ok = False; print("NOT READY  STRATA is not up/loaded yet (start it with cell2_start_server.py).")
if g.get("status") != "ok": ok = False; print("NOT READY  the web-tool gateway is not up (cell4_web_tool.py, ACTION=\"start\"); chat works, tools do not.")
print()
print("RESULT:", "COMPATIBLE - this Kaggle session matches the backed-up implementation" if ok else "NOT COMPATIBLE / NOT READY - see the lines above (nothing was changed)")
