# =====================================================================================================================
# WEB TOOL RESTORE (Kaggle cell) - run this BEFORE the start-server cell. Runs in the BACKGROUND (subprocess); the cell returns in ~1 s.
# Restores everything the model-driven web tools need, so the Kaggle model can call fetch_webpage / browser_navigate / browser_extract / browser_screenshot:
#   1. the gateway source code (embedded in this cell, SHA-256 checked)  -> /kaggle/working/web_tool/gateway   (an older copy is backed up first)
#   2. Playwright (python package)                                      -> /kaggle/working/web_tool/pylibs    (kept between sessions)
#   3. headless Chromium                                                -> /kaggle/working/web_tool/browsers  (kept between sessions)
#   4. Linux libraries Chromium needs (apt; these do NOT survive a new container, so they are re-installed when a smoke test shows they are missing)
#   5. a smoke test that really starts Chromium and renders a page
# It never touches the STRATA server, models, API key, llama.cpp, sshd or cloudflared. Safe to re-run: nothing valid is re-downloaded.
#   follow progress : !tail -f /kaggle/working/logs/web_tool_restore_latest.log
#   status          : !cat /kaggle/working/logs/web_tool_restore_status.json      (running | success | failed | check_only)
# Next: cell2_start_server.py (start STRATA), then cell4_web_tool.py (start the gateway), then link_with_pc.py on Windows.
# =====================================================================================================================
import os, re, sys, json, time, subprocess, pathlib, datetime

CHECK_ONLY        = False   # True = report only; installs and writes nothing
REINSTALL_BROWSER = False   # True = delete and re-download Chromium / Playwright (normally never needed)
WAIT_FOR_RESULT_S = 0       # 0 = return immediately (recommended); N = wait up to N seconds in this cell and print the result
# ---------------------------------------------------------------------------------------------------------------------
LOGS   = pathlib.Path("/kaggle/working/logs"); LOGS.mkdir(parents=True, exist_ok=True)
WORKER = LOGS / "_worker_web_tool_restore.py"; WRAPPER = LOGS / "_wrapper_web_tool_restore.py"
STATUS = LOGS / "web_tool_restore_status.json"; LATEST = LOGS / "web_tool_restore_latest.log"
TS  = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
OUT = LOGS / f"web_tool_restore_out_{TS}.log"
CFG = dict(CHECK_ONLY=CHECK_ONLY, REINSTALL_BROWSER=REINSTALL_BROWSER)

WORKER_SRC = r'''
import os, sys, re, json, time, shutil, subprocess, pathlib, datetime, hashlib, base64, io, tarfile, glob

CHECK_ONLY        = False
REINSTALL_BROWSER = False
WT       = pathlib.Path("/kaggle/working/web_tool")
PYLIBS, BROWSERS, GATEWAY = WT / "pylibs", WT / "browsers", WT / "gateway"
LOGS     = pathlib.Path("/kaggle/working/logs")
MIN_FREE_GB = 2.5
PAYLOAD_SHA256 = "b6ea4e521a209b884292e07857ef692c31de7822d1f33b8fcd86fcaae0d8c2bf"
PAYLOAD_B64 = "H4sIAAAAAAAC/+19a3vjxpVmPutXYJAnK8AmIUqtlttU5Ixsy3ZP+rYt9ThZNpcDkqAIiwRoAJRakfnf97znVBUKF0py28nuPtNM3CILhbrXuV/GWXqTR1mwuv3DP+3To8/R4SH/pU/t7/7h4ZOnukzK96l0/w9O7w//gs86L8KMuv/Df8+P67o/ROF0EeW58808S5fxeul4bxbh7U0WX84LJ79NJs7pm+e+kybO61dnzjSaxpOwiKZOMc/o1cB5nUTOWM6RE+dOFq3zaHrsRNdRdutM5mFBRT+vo7xwLqMid2L6L71JqGq64HYmaVJEH4odL0npe3oVR/leXqRZeBk5+TzMqMo4Km6iKNEN5T51Tu1Sb5NFSr05N3N6Wswj01WUTPPAOeMx5OtxV5ejzgotL8OrKEcL5+dvv+tO5tHkKpoGtB478XKVZoVD9ddRR80yTi7pa7xEQRZOonE4uepg5JN1lkVJEczWxTqjBkMa0mxnRivp5BE9jItbRzXIfYzW2aLjfL1I0d3OzovTd6+++WF0+vb7c+fEGbjdbpJ28zCZjtMPbseh39M4D8eLqDuNrrv5fNld5zT66qPL1bpaQKsZJXmcJnm1HKO+zNJ1Mu0mtKJpdkXzkirLdRF1w/U0Tt3OjlP9yKhmcZYX3WydVNucRSHP/OQiC5McO9p5SUckfJtSi5nU/SnvzhbhZX5C/YQfuuli2s1XtIrdPP5HdPLF0TN3uPPulBbAfZn+I14swr2nQc/x/ra/f+y8iJP1B+fDs6PR0aHvnK5Wi+jHaPzXuNh7+uSL4MmR4/31h4uXLzrOIr6KnO9piVNfjnK0t39wSO2ch7Mwi3X1c9q/IqQmvqeh3oS3e/tBz93ZmSxCugJfyzF+l4TXYbzA/LyzD5NoVdBa+n06OHleq/oyTGg/sj6v2TSaOaNRnMTFaOTl0WJGR2RGB2eRXvp9s6p4EHA5f6OHNHNdr1rrZ3rC5zD4n/jX84+lXA4lPXyVJtGxbmdyRSXmvAYvqMDzqw2ubqgKf9M3ttJGTnAAx4ZK7za63XCd0NFFWc8U5cUoyrJUv86d/NHp/saPs1qPF/HE8cLkVk3ENwtLJ0+t6SyRu0gnzFpWurpv1wk99JayJwyycN/1VNWq0e1ybsK4cNYrp0id/1JN/RcubAqwASBQWbUR3SY64yNpALtA1503LfiO773ZmJ+D1brwPIyQqvjl6hfZbZ+AE1VO8CSgG7NeFJ7q+0RPx9SP+Nihhwt5dIblpibCOI8cu8ybuXqC6Sqiw00byK9HBKqdO9XyJnfLpWSgOVKbrRY1i6fWYsYzFDhxUjsXWDvrBPYroILnyE+xV4twOZ6GzrjvjIMR9+ihj46z/9SvvKamai4aYGjUN5eD5lcZrxPJStxFG2tKhDBWPJPqJD5mrPl8XUwJQ3mPGKuCCeUoCBjm9XGobb9zQWsQxnOpmzRdeNbgqCtXXzS3X7149Ig2NtHzx/NFJNtmNkbe17eybEGXbH6vG1q9SyXUq96Q2gLcxMW8BFLVjaBNStKiAtYIrNSKgjgfhYv4mi5av46dahCxhH8XMhZac6I7TuQiL9J01XGScBmd6FtDKGoaRss0IQy2jqoQNuAd88pjxg00pjePF3Qn6e3q4BQU0BD354DG4fltswdEyKNiRGcxoaGP0mxExfHsdjQJk0m0oGkzmUS4MGoeY/O2wJSZnA2/9eR+HeZR7aY1FnSZAyPlReZFfuMhjdi94CVVtJcLKIFXaNvcObU4BqXW8owoBppDEk2K8gEdiJsow/Rkf2gKjTXipVRTjPTQ9dB4U+St2q5U7kcwWURh5lXhcX0nbLzYr/wKBH41wHMbHDB9VzFsOVpVvg1aWaQ0jgbeLcGuHg/dB7OWWD0FYuw626fK1OnK0PgBaPxRuIo1ocq/y+c79wPqncZdrJAHM7dsiScknYC2Ehh+rHBaC+1Vb+1zx3U8uiPOTTQeFQRCsfPEKUTEvzpMn/ruI7aYiCBaXCxs36aKqrP2/Mrl37Kz6vVgongnBbS9uWKqGKZ0HLov+YlF6xv65eQILK9fJ7U+P3H2W9ZVkKFm01TtqePJN+ePd5VWNr5D7A+jzLvK4VGlG9f/rVtrxjKjLQNLmDq8aLSzAj6CfLWIi0WcRLnnD3rDQf9Jrzf8/TadOlS/DGZaxOOM6P0ot8/CtvvBF9Ig/NqNnFHvigpaxHlRw7gaZJWkze8FXGZxEi4Wt/37Dp4BKVv7rJ54c9IDppSqh1p3aN2GKsiSEbYRirm+BAbSrqh5qtPhJvwKeGsjwQau4v/dYWMhHkFxgZdvHRgR8V6VWPGZGVAMuwgB0hmVscyCpQO7eSmVUPOpMgONyQKjV7aep2mO28BFN8TdWo+btJvz1Ylz2Hce+/mjk0C2Qg0VjiHMVyBB1qvmkVF7l9AKe3Gh0E7Zt0UljPXsDIYqn02KD/R0HCTRzUjtl3cdRzcA5Sd37k08LeZEde4fPOsRJTqPAEHp97Neb9Nx1tTWiNYhKU7enYLLnYQLor+ipPvunKivn+juj/JJFq/oyieAAVMNNifY9BHu5iINp/nJd+EijxryiRo1mF3Hk2gE6QbBOSLzQHNSN/FlQmBiNC+KVS6gRbfnENu0jGVBTgZDa0VETEMVaJrY/MGQIPd6paEUMe18Aly6PUTHTEdcj/rysAyHh0/s5Z1Gye2ouF1FcoqKWhOqLwC3dJ3RBLgqtTVwl5CnQJIyo5V3h5U2Z87lOsymXgZxS0cf5BqVvM4W1Kd6FtAvwjeEIZYRldIvAdKe26c+9gGlNVXWgGHyEsFDz52GBY+Jxj3G33BMI3BLUoQHFGiidbS1MSYJ0CA2Bg3xBqEhtSJBuCLuZ0qYT71xJ38JfR1XO6MhZOVKjm8ni5jOnNvoWS9EZakxiHKL+h/RMsMzI+TzWNDHB6KdEJe2tpDgjbnfUXOD/v4BIU+n+5Uwv8c2WfD1i9ff/PXsW4MG1SQJE1tvevSe/3Hr9uC2EogI+KnnfvbZ3me0lXwyayIQU2sEdJ6jx8K8oNjwG1r+m1xjA78G+1Lnx2h8zi/mQsqukyJb5wDagLb5Y4n0FcvdaDwAaoxHaGFWl8xn0MUKiZcaKTLNi5PGfZV1HoUTNK0rjnBjD3o06M+cfVB2leUhtkUQgpnqisbUOtGtsJ/Q63qVO3uEBG4cIqNzIi4jLQaPlwwrimhxa02T+6ViOihlz9O+Mw2IJQPg83y/nW0aEG4bQhhokDTvIN1SngYN/lJAAA6O2y8BpouaWJMA/0CS4ubztIDsorepU2WrS4POVQM2Rte1mATz2tEv+Mu7jV+BpACdGlaybKYp7qqQhU2c/t9A/5NFl7Ss2e0/UwH4gP6vt79/UNf/7R8dfNL//Yv0fy/T6XoREpFMrJWjzwNxXfQnnhRgXddLEMzX4SKesnQ5cC5SJ5wS7uKXCCQQeV1E9HOJthiV4kG+x4KLaTRJM3k+I86U2UuWCP679EaURhAEfrBzQeT5pWhlnHBdpF0m+pQisdl0IbzmMUiIeZxcOhERcwQWI3qH+MLJPEwuI1ujJ3+IPyS8fHW5LmJC0D/ladJx0nxn5+3Z98/PL97+nXUfWstzgflt0+1AjNihB0K7xmhoFWZUSFPKOw71P11EmeH1OyWi6jiK0B2NbzWuqYuupHX+WulCeDSrHy5QndHgHzeqal9mhPzLGqbqngcI4eqjZmLWC2LrMN4qDgelRQjB1aeCSVz9nQgXF1PRsmyZlmvNSz+pTNUt56qflyUb2ldWJelz98BaaSHNk541Y8Wb2JyKmhwdNb0NOXEbrBft6wX3GG9CEOSDgJvibjmOhwInXIA/vdVXDNpzMFwQpgYQQIDqcAzzD4LP12wppoML5s0Sa4n1WR5ggkDgOMcPzdZSq7VtcEk1zpIdax/Ruywr7iyurEe368Tla+qqQdHtpVGYCxjIt5FcatQXPA2JyxJ3XN3PAByrqpV79DcYEaVWzEcjQt7bWiNimV7fBHdLPjRazKVxfQoVjKdXyJeh60PMg/ZoudW40UAu6lkhLioVqy0PCh4/VhFT0D1gDksiscB5eAmeSKMQ/fMXBluFvmX+cGfnt+tpul0LXjvef5y/ftVltimENQRRuB0F3/37utoR4U8aEZPkXdO8bldqXWjw9MM5OXFcIo2jyyhzK5LsOI8Tgs6JvAdtl691l/8ZLtaRaC7d6MOKRdiObsTf3ghVKSm26+31ZnQEaVrAPNeQk6umLSk5iPnre3qildHvY5FWnh8s5IvbdX1qcxpfEr+8tcFHz9NaxWS9HP/WRVRt3DMz8DF6hR61mFiKFqmdBgRoyJ65xXWVI6yxXY+dgLU4mHoUJo9ZnUfNSG2uknKI+IHAHZvVzCASsuQYZTWMhGs9Zip6yI254CAll/dNhde8OZN7OlNtNvoKsyy8va8r8FS/si9pUwG+erWZu07y9WrFMNZhscod/QsQzLBEI7gR0J4nAEkhRYNC3/JgcseDyi7hmh3R+ed+4LxLrhJYj2myVNjfLPqJR3fsKCgqxeFqtYhRKguU78kBUywzg7Up5LEQdyxujahXOus4PAAl9bvb7Fj6WmsVZXxA5+VC3m0gtiuHuCRM6oxBAAMQO+kYo1VS4VWWrlgiyIshSAZlUVbELP8jvtbgxiucVfRY2dMrLUTjtvpq/KXsaF1bM2f37mqzS7SHSC2hrBGkyO/7G6044R7pPNLOm9Y1NmsfAFMz9Bb+Dq6GRs1Wl8DxPOwZQ1oVZ5ppb06BxbNE4ut6tbnUZFXRAlpqdRRY1Yw59GVDMa4TLhiYKsPK6w1NO8O8a3pL40I1P1kbmQETsx1zv/2Gbq28JsrApT7H6pT6WsbXGA3mFtFJNhMTcKb3QGbGFYYPdWJOJpTM6YwOAl7excu7w629P4QilJLj2ne+shZoGX54ESWXxZxW6bD35ZH/4OBi8HGps0ixnsftBhBlX3+2+4oT01fv0R3lc7oGj5t0FZHWR4T+42Vzh/6sNkc/HsqpqhWWsj7iQZcrB/2yWcyM1ax0uvqgp4lspKIiSpyUGORumF81hxF+aBvGV7pH9bg6DF1YSi7LW3Nt07tcrkHzzh8+ff4//Ggb5f+b8r/DJ1805H9fPPkk//sXyf9g/w7cXkQimvvcycMkLmLGtwRzSu3KTTQWY/2kCAjsT4n1JsShCCctY1uF02kW5Tl0kYQcWE/TYkW/zhbg3FdhlkfGpFoJ/y2Ta00Unjrv3r4AZaHt+G9CaO1ncDVwxres2Tf29qt0EU9uHQ+FxGDDYB4gPg9nEVuozNMb/OXHgKM+T2Bn9Orsgq3wzRyCeDVShvJe4gt3z9yCDKsX8P/2ngHv79d+9YKjQ/693+OCgy8qz4++DA6eqgpHXPLFQbB/JAUHXPDlgXrj4LD8faB+ywhQ9uxZ8OWXlVr7R8/shr98Fuyrgqe64Ol+gCHqtw56T6jC/v6TsuTgUPUuPw975U/pu9+ngfJk+v19/fXosD+bfTmmZ18eqXWg70eqk94+/XhyYH5Mx8/sggM0ya/NJvzeF/w9eobvsoyzGT945vrDHaXxHP3w+pz37c5ly4J5mheouoyKUCup9ffgMk0vF1EANjxLwgWeabTe1ZWv1sQj0LZHuZbJsFqamg2mOKBZ+frGDOL83XffPf/bGcbhuUFlIPKLv9n9BouQJZ7BPF0y5RhM0mylq2UhjYB/rLL4mlgmqbHATcxUi4qpokMqdvMejq0W0Kwgb7MPsvrqwTCLK2q1/59c6PwN8xivtIEYeMgjphmoLF5dH46WoKCmtmliX/dkV9BNhcmtV20uMT+kWRaHlReLr2DJR7F5hk1ysNk0+spHl4t0HC5oCUaTkBiJDkxz2QECzFfDCUKkvnm6uI70YmF7REFP9YvFyVHPAjeLhaPWKwKV5aCyIZalgY6TEgTJbsACA5TczInjl4pxCZs81kYSCxh/oF+nVE67PIX+NovGcYIxAhbpg+E8f5P7hhG9im5xnsqR+lB23ChBvFKt7hgL61HVunoeF8yyYHmYLKbmKrIhVMA2oMkuftExIBqVFqOqdMWTfXVAmBVqPVcYJY0vTmYpm8rgtxCRTYlQlbPSrygu9C6MB4dDjAXnIoyZemU8glmgO7xQ3T9ivk5UnXO6kKPzi7dnpy/9TYML0w2FcWSxYsoYUeGfmfvtq3NiO9Kr9UpbNmIod+hyA8YMckF5n/5vJMxaOIDpNNtMUn2krMbUm2M2XR+EMmNMWNZEt1jecH+ou6J3mp3w8ZOm9XlnZVhI7SRd5V6jh+HdURu0zhveNjmAewrc7GmQ6Yj9vMhMtGpdzRdjDLBrOFonyrAg7BNGYJYj9LcZMTx/c30oBrv106vO64AaBMPh0dnsSEcVWTufS1XMl7vN7uakNMMyN/s/lQSKVgQUBdY7XRdj+MQ5s6iYQJEYOEYGdQ4Q+Zbt6juOfeIGai3jVT706QXsg6FgzAVuiot4dCyDVF4ObH8lUub6drrRckXkDI2zPGBgdukVsNYHvcNnjVcwqZJp3jEWT0Eehdlk7mXu4P2HXq/7/sNB7/2HL2bv3w9dpsb81qZA7oU0ePg4EEKE094eyrJ0AQVrFk6gO8Jc4FuYExkHBxYLVKzExMzQerA+E7yDPreAh/pIluGCNmpJ17CyFqtALMGMhHa7LVn9noBsdfCUASBXQ9tKbChyMce7TCEh0N1sdv2yb/ff+YivAkLT1CpWYBXA0BE6HfkFqTeRjtO2hc3lzEfLcTSFm9Yki6ZEVseE8HgImIkahuqTbzZdiFWAb7oX1/X17INM6SiCKjhC9da9hXqRgBKTKfaOgYw/wfjxhfrw6Aa1LjdEzLLCosN61nvshsYJS4K5L2s/0aEWZeICN/eNq9zh342mQsxuNcWZbHy3sXZNsHPiVElHmiNTd/AZxrZ4daLO3wJodwXSsgBJgUaWDAkqxx75VRXhqgpEtlIk/u+kAyx5N8W3/epGd0bfXNBZgfUo0adLmBlbMKT3jP4b038T+i+igv0ZA5X1Qe8g7PKfCP8eHfGPoy+HtB6ji1P2dq60+Gdv7y/++/wzjy38ibpd/KJt/Vdpkke/mPL8F20j8IvRXv8CA5Ar+ZcA+C9E/eUpPKl+iZcjthLBF9rfX/JbWo7lL3Q1Y0Dk4pf3v/gudiJ4LlSiML//iEZs42zpJc5xuxwF/PbG8TS2ISDTUdGa6PYFDgrc3rvU0QrG5ETsYfRdjN5ZhmyXLA7sk3S94L0BsVgypLu5w8AyM4gE5BHvRJCvx57rMg6h0VVOFy8sV1CoeEmo+M9Y+N7YJb5+GcD5e+Xt+9aPA5/aUkjUzD0d/+SlVH4Vr05gsghBql+qfi18ltb0VdXlS/32V6p6p0Gl3w/Sr7DbH3Bb02F7KzWlCxEP3nWpXaA2BCxVWr9Wrftau3HNPWi1xsZez3Tnv4H8L7v+J4f/eED+9/SLJ0dHVflf74ujw6NP8r9/xeeP/7a3zjOCZslelFw7q9tiniZPdgDuLt6eXpzC1roL4yFHhUvoE6RzXq+i5PR5F9A7LOIxsb0EWlcpYT7He0Mo1dm73t8DCNxDlUVUiJsLg7wc8T/oys0ygqTigBM5qjM5jQxLs3WS8yM2S4TXrdgHvnz97dkL2BzF04ip0slcqsDiD/CVvfszEKv8Ors2UWFOJMuxOPtoE0OmAbVGOieQGH2IJmv9ohI0slMbiF1gHhmZ4g2kEjiDPNjhQCOWFaL37nmHV0EUNR0HFo4gE1ZZ+iGmRgkzp2v23qOBy/QD5+s4EdtFLS3c50Eec1+nb56zQCDO7SVDiaf8gdLLy2jq29JYwnYwbtRmjkr0uoZ3FluoLSqSWdBygRj/V8KczJfhBKZixZxtJ7FcaEminPBLauNUr/Ax/uHi4s1bWcIftB3khe4KD8/5FWmjJY6KakpeeUM7cMabk6IZK/gB+PfvVMHOzo8XIFxlnMEb+usRf0rnOqazJorBH8++Hl28fv2CKL+XZ+AQ9q7Cy8tFtKeCoexpJ0PXJ6b4h7O3Z/UWR6MZUSyjkR8o6o0ob0LWNPYdWu0AdQf9HnjXAVA0mvAFW9Po9hx3dUtN5ZBfWmPLo0KJGj33zYvTv//49vn3P1yMvn77+sfzs7fnozenFz+4divKFjCHnlnvtRJ/d0ojXufX+JSlPxPnfnbYO5A9MW7Iak8r4U46LY6b9zS48580ieevXyHCC4db+fbsu9N3L5TUlhmQfiki38e+MGcAB7Iv4VC2XkHgEi5RDQeuv7dnavef9Z6xbLhqmtdn8WTVVwzKzRHHv8Hzo44U8NUeraJMHtGTQ/WkSItQEZ3s3GaKQYoS7YfSg0PCWZX6lcf78ALptQxDOVSYik+e9KQhBXgsjxJq5Sk/wtR1ObrW/RLzGGfRhN0rnqoy7TQ3Gt8WHFPiiaDX2lCqnmt9Z6BEJkNqhvY2vgxr7i1oqONsd39Rw9riztZvurPVBsSrp5rL2QpYd6WGA4vgI3sItIqgwuvFOfHUUQKvE3ryBfwQ4YJyI9uDYV/TZaFHbM5bHUOcwEBnpBCFOVBi+OuWDY9o2WFlbK5l+YhuptqIeEk3xuzC/kGvVx6YcTq9HS3HvKibnW+++54uBKhaT18Qf4d5cnoSrFcAvB4gecCG8Z7qFOxDfBnggQuoRHvOxDecDxUr/h2BrFdp8R3Ot22TtyX0yiqDRePMblm5T07FLKXjAAieAODlBLmyjKDQDKMcyG0elqKYyq0u9SJwn6a3ow8xW/8Q/6Mk4RCKQ3FwM4+ySIsSSnzo1bR8YLDfvWFGvuPQlzev3wIJ8FAM1BhqVcfenusPuvvDIKu4PB5bb2Lm6hdxRX89gz9AHYsI7h0RRh5RBdcXScyOErhQUb8Up0gLFRRikA4YxL2cA1J1oQXaQ/yYaC9cxSPC69XN1ELCnXbPNummOghrhZNU0w8wii+c6gwwfuaSW4gxltLSstsjw6LvvHj9/XcPodvvfxxRNVkgr30NNOIl6oXuDJ3nmavv3Z2mNALzJUlvPPMD//yDgHywLiZ+/09//9PyT9OLP/3wp5d/Ov9fG1jJAztimApBB8srurCe/NChGWh9CNimVzr6y2ixJZDWsXPRq2lewDPD+3KZa3txRDrgyAi/cuw/9P/0sv+n883/ksAJaJA2f7UgGsyjDeo4u3+mywdZw/SrXX/j2mLzqtaHC+F44WHmcMx1YcI/STGVE3ddzLrPaJ3pos/6zixgUtnjYX/uuO9hsLpjnMKMQb+/o0gRmluVEvDopkmAs2PnDRFW8DVo0GweYJ12yD7SNOcIArLRii5//EHcBahzsQT4pviw1etGPPckdFOsXVTKcGoK/FeCq3E9HqiahoRaswz/LWNuM/uqTwC9Tkvz/bvn356++gZUoTIC+Hu6JuYgcViAg5oAYoiOgyB8LAeEmiJbKs+pd3mk3KaE/zCBCyE73jWRCJQbk/Wqc0sdTVMl8hR/kXl4TawGBBnRhxCMlkQ4UKI+OSQusVii69C9EAN0TQefNU0cBQEts26ToyQEzrfSSzkj9HAZJVFGs4EpKa3KJbUADo/bKcL8KudmsBI0SPqa8frrQYCFzPuiYYHnL/dL9ySkXumUw/da0SsOjxfP94BjHG+M5cAIpumEjfZCcV0hcBVPFgiP9fbs9NuXZxjIyzC7QkN7WXjDKIqewuSWDqcaSJ2YYDkkTUuTu3x9/oOI2nN2kuHgBU5cyD6F4F61ixkBEcJ8bCST1SYmJwm2xXFRLCJR9eh9aQxF0S80ErqGV3A7wrmDq5bAH1avGHWc4pi5H8U00THChT92mqQPNUqLSRQFMVX2q2ZjcHyXxAwz75yDjwwXsusd5nZFZon4KuGsgGNTFIkdLjO+tcOX0j6BnqQ+MRU+ETPQHL7p7/zsm3dvn18QcopKltms1/hWXw7ict+9unj77vzi7FuHJ85cCcYvAvaoCJxXzPeqPiEZzNZMjubSK4riKbavo0JmiE8gH08+tB3nMoXKBfhbxpfB08gZR5MQG08rhpdFuMsNsIhBhqgrqVtEoHLKMy7SY7lStKw4rzGHIQwLXdHo1CojDmPot1ArcU6fm/U6ZcmFDSEYPiiAwJfMUbSTFpaovTl2JjisKMbtx4gkMGtO4+I7R+cGRhryltJzp1kFhsDMisaYcMRXKJZevb54zuDP/UZVGUe8+s39wpWA5ry5b+/kToVVACeiDgXi9EFKbqvLZLY0cH8nHQnPXkQ/GMVHNsPIhFkLtgsABu84n312dVMiFqbcp+vlKvfu3PSKiH4VfsTVQfvMSxugbA6oF+aTOJY4JdpVjYbKOMkrJnbQG9t1Qo7ACD2OaPE6zoC5ENkYaGCJvQNE8fUdYvVWGflyBreHQhlTG5dM5WZ/zJotQG9F5bGbJtwDwxur1Lg/4BE6Y2ZfuXQqb85yFajVotdi2MK7c+Jw+BpP8AAzFgZvs79LICMS51ffDj2kyGHxU1YbYW1T6RwBBCMhbZXEb/eOvQd3A+dUiziI+RmovpoDgb18h31FMNmSAWCfiBPH4ttonfyaNoOKLNck+qXJfSVOxNK2vMEaEKmi3USarEFz1m7VewYLJPpY4MrGLEo775yxpSKPqr48aL3ilcxOPbLx7AqTuxxIgpU0Eo5ki28Wz+a6qp/hIVR1NPQyRtQ6Pa1eNtPsO9B/uYR6g5/SOPHwpl+fp4RqBBELHdqS2CaelHHjJqJURTDl4Vgq84x9RNvCuqKBSmxXzZArmaV+dwtAmLki22bcQNUVEr6z293k7sZu2ph0VyLMPNSPVl8TBq5x2MLxV7poEf49rhNFZK3LF1tar8t3H2pXIs1tdh4Rx05C5fCayu12JhlMViDWMALvQFASYk16/qB71Ov1hyrY0L2zg6dbhJh3I+FsRhsTBk+HvVNHF7BYwkm1KDazSPuTKXWDRCRxlSAJIBx2Ti57QKMh7daCmgi+1qxZOgbi3JRGAWyD2dZzueKmMsfrUWRBKQtDlNIJALrQBcBe5vxV9K7UntoiAwwFFXKnLciOyJdwpeQxLM2pSV6HFZMoBFHDC32J0Tbo0/chXfldKF4GcitLQkZbjF9qnRbikBPJSnd+uCv+6gy2aKMBtMTq9OEdouq+AXlLAXgYvmchNYcIjp6JDqQrqymBBeDJVBzWO2qfFaj6nSxDlGzM8UTc439Uo4pdf6caEyfQuvl+Cw8vcZI7DgtOnHy9YgMmUwnFOiI51+RwtPgiJJAePI5C4a3CW+BV4kSTEREzSXHC6N9QRchPMBFrC62MdMJLUOCF0bzpV72rOKGWIHJjdR3ofWX9KV2WpjR7xsiEZrggbqI0G2QRrvI8gKg0ifM5OEn6WRr3qvU/MX3bZtXEy6XTWy0NVjP0pXTgarGmROmlrzvKbRFkm6XFC6Bo+0bixCL0UV1QWka4MLesqX3QMZQqASbRV6Dqei50vqxMa1H7uh37tmP8hEDv3NN1MU+z+B+hiuQxc7+OiBYh3PbXs79DwKz5i+6FihLCzrwTrr/Hsm7LuBdxT3hIdA+1xZBXsXXO9En6txPngCC6MuiqnlxdichqFr16BPv9AAEuppGnRGesoWHBnFsT0bmliM52/9QBrrmfqqvgTzW6UDoFDJnM8QiAISX4Spsw6A2Py8gp6mwhGtd8YH5BZyOHjR8o6p0LRnJYWSmxVq/+JBXkp6Lty9hcrPWSmwCNojrqtdOszO1hj4T/WOOmXaVNBFWQromTVacuvAII3XuW1xZ515ZTSOQwK8Rij8MR9t1tYbKn0tfgaX+4rdEpmzMOvn396myISGY05atm4IPajk0fDH3QOhy9ds0d4K9t81VV9XnYNtH2czMFC6UPBAMrvd/VPZkA4Cy0R7bacoP0+ZXG45bwipN+eWAQyjibHJcA1nqTztWkuQ+qA9Nrn88g2pkuBqZ4aDepCzvVKrUgt+DY2JFdd1GaFMrcBsNmIEYsCVexdfSaMyZcEX1gF2OAtHiqlc7Oo0Mb8c0pOWUUbDatQddNn1Pe/AG+DJlLl6/NkOn3sPBtHcxsZp57MG8NB1I8xC7M9I97GrF4/0ZL5TPdnFVSD0tMoMY6ujVYxoJXLtqphq6/c7N0IUhD23linUvqVaCafQD6zoC/DGJxO1FeJ2xHzA/8IbrD9m4qeEWfZpbeDFquzVBEzFLaDIJVgnKW/pQAXANaA6/5r3RuAjYz0tNhkyUI03Q64prEvUJ8reggEz2Co0ssV4Th06tIEgSV2Noq1LYM/NvfFkNkLY5Fvg7PQ2+Jpzh9kUe4HUSIr6n49xLY2VZhH9/gjkoqI0Qk0TId0RNFxAXUKEgUKcpQk2Ig1i5jAj8WbQhwJ4RX3neu2JZLHQLLINmyY15VfE1KazXFroD0M9RiIWbMVQnZcUlEYog2AbmjbgOzmUKP+mV4LZqtCpQgpy+XuBtDxXfgDlUEbEIbtppFDBUPpBqsPuwwn+jrgQlnJxIexftC9EYXti5VozFsjtViSluYhyX/80yPKhKXAHAZbdEO9XwbwmkLBRrAUIm5uDMd8evuca2YAdlj3RjRpQw7UIHw/MoEwZ/ab5XOOpeV68a7iEXGF0RnFgQMCCc+GGLT7tbZ+Up1g061vbZ6aqFLQGP3ffI+gaxMKzpL/znaNHkroB6irPB6HQvQqjFUoKxuQyE0tsg+KUGeAjNyThQsZrJFhVEBi2O+jdKVZicaZ8xNlGCF5Y+5EjNeVySIOC5WIDYTsQaDkpfXwq2xGKjjWKZfHacUOwhBPFqFEg+cA/0Q2d3j/6sjXRqZ1cUXyvRsiARSfNN18i0WPSDlS2SH3mfqmdVYRLwmBNGtlj939i2gPCk+yPjAEa6XHqQIFte1bJWwWPAA21pSHeD70tlovJ5Cj31Cdy1h6rjsnq+CtUSIYF8T1JSWc0OuXQ7xq2rVqiHcUDWtF7xeu2FiRy+83xoQHk1VZS8KjFqttnG8zmdOL3hWhlAWoF+y4zhmHR1bID+pLp+SsymfEDpmlfWskpiq5YGrgemJU8ICm8yQHehVga19Z/yqV3alYV1HSJGfa4U7lbBJ5dDR51dOrzrgykkVSao6J3RLJRuJHJE93vw9tbt7WF3/uHRxYc1imF+JAbTYZ4vy/YYzOxZwT3N3ammJjKyzBDxrSeFkgR13oADE0LkwpAKG7ZjsRGqsgaPUq/CAFi0qG2WItrLUTGp7CyLasph4jqlRU2pzDdaQ89Jpze2v+7jnsK9ixUImatn6GGLoPhWlFgUufHbNHhuAig3GMllkJkDCFnmZ0AwzTUQwWmbC59iiIhVYpIYGihIF+FryScot2QPt7QR9LbfxVnWBCFXvGzBIbR3XeG6NiAfe5LGImLk7arfSl7paxrFQZt9/vGW0Ot/Rh3lYis3Lg3x+8fzFC3WUZwp25X1OSOfAhlHbHoBarZwMfYmax7ULswI5shLnRG6WwJOKSwM/J4J+up7gOL+h8wOrnQx2FEmYZfDUNPkOatdJg7Ml9nNg79jQIKalTR8QJvCWNXJCO6FqdSWRNPPM22eaHxPcKsRR8jA+hDYHzy81s9PYhAN4JZtTcrHWrsUp2Yd1U8Ou1g8M3YIOapmP1b5OY4HestBu/Xiq8BaJRfvJiTXBLPin37/nZOEQffPi+dmri13JiStq6rk+YBJSQiJfhJMrHbRGunM87chi/FZUIOwH1tra6A5uS/tqt9zIdgC8hcVuPyh1ppu6t8QdzHh35BojBh2yWRIfO8mbIdbiBslRN+MfihaLPfdtBYpCscYAAN7yS044Wvr5gC9I1MqD6nLu0M1uSze7HD2BzYJg0QK1AhsryLu89jE9Szgbp1atV8wgIHKomkLUYhnmUXtiJ4HaOCu8Bi3G7S3yLHywBA8AVUuAIxt3rA6PLb2bEbcwQI9D0aZiJhvnLhz09496w837xG1N5FdTsht7Ftp4sWdpvLQtwWItJm3rXrdo5Z/5xy3y3ZoQ12jot2LzxsVaybJU814JJ1hSykjtdmwTuJ+L0k/GCBIJDIi+ZmykU21rWRFwsdmsfatGLIa0hIWVWym9bBq3ideMrmMN3g/KIO2c/aOj/pqGwMNalUTxDJ1zx/4Bgaf8XW82fMvXHOOEex1uJfKKpbKZYNbT5pi4WNnyBtVstuYAQRrJr5hcf20qn6e9g47GAhAnwahzyoQom1tUkG3Vl//O5WeuGlldUIdWsZMAcsJSusbzCJQ1MXBwiDDYCFldzQ+wvdGEq+Idr5WJgefC5neSqUFR+Du0oxXCP3jtPoAKjiPaXDqhA2siQzkuKnMu7l/jtMZb3yVsjZXjqMvTGOcYtuaCic/PzxhEwu/yFgS+3trJfJ1cObOMxXZGT71IL0eKylCq6s9Cv5ZybpqOvj+7UFkNlCG65D2iYislMdWDYrStIitMqzXftVd8V6v37dmLs4uztqrypFr79ZuL569fnbdVV49g719myEmmbDOoc5cTHdRBtGJ4SdAhtqWiOmGcJWWQik05Q8DeB5HXyDGUTE14Bw81jM4fT2D8HGVeVQ3caVED3/uWiQILOxyA2bGdks0WEHk8RY0EdZTjZtOoX5tJ+TQ3icBvYH2uvCvG1hqHa6LgGgmS5zr1nmpGoHdVRw4VK7UO15T54ItSkclxTUwQGFsnOhaNuquNCJs9fOiGq7jLvkaKkK8rKOD7y2E6qKnRNL6Evv/K7GgHfkbmlzVNOWRyjAiHzVM7NSMcgUzuVPquvbP+ovPP3ZtIU5pjwSfum9xubpFK9hRNvEfTXHBKQjvFkxQ2eRGrSb6ZZZusMNli1uA2C2sppZjdbk2jJnMHTPLU8tQDlXlfZ9C9vIlXokruOKUhx1vkO+ZSvxZcv2H9WRXesPnbOhGTxqmjQpgRLpNBEPGGWW/usYZ7pqzhtiRTL0EIe6zeGfM4m3lzTYgcw8HwQOi8lAmAOMmJpUkVdzSV37yuI92S6c0cR7XxtVu3XtUTqTbO2+RjDWoOwRWUFjI4qTgx6ljCmBB6zaq9yrGMaItFyIM5qJWt5FqE7FXrSCLJYYDYAoF5sw5ks8T6BaudXrHoXXJpCovNXoo30birdggVFP6mCsrDm321sQbsCQz+rEq6XEBV7mqH2nuMqe9P8mmcZ6gRTQbK4DnVHJMD7Dx8xb6zUElaClBLFL/FBbzF/7vp++1vHhqk5bZuLa5HO2TzWuoB+wtD8tBSRcq1R3GZi69Rz3rqW8ap9XpS7uMalZl0GRptAdmJUmU0UUgN0zIe6fnGfk1IDkaGfJQTxldJKWys4MCm3qbSoa3AqWbvCOuoUnExXR2WX1LJ4luJ87haehVHIjtCEPVLEUKp6t1FmFyu2TinvDrzgXsqT8+UVyWzSsRrwdeHuO6d3ww8HmGN1w6tDMCRDeyUOLbDG9Jx5u2gp5k3uEqeacu4pkmNUbChQUMFtUosrpqB+hDnNp/RymsPVbV3ao00EBIRP7wN3Idpsna6bOexAgVhDE6UCeC+d/T06ZMjobLCPCwInGZspEbPNGWlrQW5ZtvMMV9ut79F8NCgGbl2lZicLdb5vAn/vdfnikCon7XSELcly6w2SyzblxyizQVpx+4H27D7zIC9mie56EtCAp5i998wl7fR/TicakODVouoB3K7lgYypXWMsIy/mVWumRKXfCFTezUSw15lRfo30o7qNT3s7d9DMYlHCxS2KhWK8ue3F417ICAk7JGhldDqjz/+2D0tH3N1sbi17Wh/LZivzLOuqtXBLYZi7n5wqP5snf/+k63z13o2Dm2KgLT2tNXijDS0bNKISkD4c5W6asFNCGTq3tn0bVswyy3b13tw+zj9D9bl1w2/GUa2acDjq6h6Oq4s63lLxeDHjHpXv75rZTBCHGGJS4vufvU8mifrb10VWozjjOXC51axezqbobhXy89FE6zbIp1YMcOZ3YqhtXcvb2DTgsBXAf45JEZ5Hn0AUTy0bKjYz8OsrCLd2KODFUInltmU0GPMM8fJFXKydA+6yODSzX/uHvTcmsfR4I4GshkK7DCZuaWHkzv5uyntCe5EIPzzoNyBob8RzeII/rQjgfKmIo9ql5/vakuojWNp+U/uKrVUKSJJWBmqOYvrVIEAi24H9yHriPFPCPJ1sZw0pccYufPdS1ns37C2a+XiKgJaxdRUl9EgGOEbOR43qJONSZrUfth/FdZqabvqzPVIbPWr0fS2ya4TG3t+5Dzde3DyY2dkNMe0qwMlBR9apgCiT2YNBVPGpYawjQJpMRiA9pA92SqqyqZexRgI2xVZoNNihCAysOqQlQqZTXtFi+y3CEz0TkxFi8Cc48kdWtqVH7tDdTlP7gYelYKe2R0SPT/YTa/4i1y9Jd1OywaQW2BBy+6QWoDEXzWLr2iUNQmqjL+jkLlbVViqDHYbUpn2s6FYfdESwd7VVeno+nK9g5K0YVpcgIKrkzxPLS6V/6KOcjboQxUkNvF9h0NctejrtfW2NnDePMTqVxhq1Rzv4to4veiD2mfFmFKycB1tcVfXO/ND0c8M62oYfmaVDEUbk1rNsnJmaN8LISxLQ+D7ZN0H7Pn3sKibDafYxaGrkVHrazBb6H4jgYnZHDLtchD99up/64J9XXS/Xs9mHL9EXjGV27kmIXCJJ/HYf0T7AZ2Iv0OreoAN8FgW9ZjDFnDrv/nIiXdL31Gj3HroGipQngJtr46zxr9bmMqKYF/cjti53FaE3K8GocpjsbO9n7+TyFsnzgB86rCyEy0G6c0ci7HYDIpaut82+j4xENGqS1TbdbR9QBrLNDyq2mxANqJ3pZEjgYeKTHBcltQJtPpgS1X1tKqKVvNs5nk0r5amCfxyuyfGw81U4MS0YRdlnbcY7s6TzRazFb0xtdyScofuEeJsIZXEXE8sh9uR3hZs/E9DhZ4AJf//I5Qoqw+rbe1dc/d/CadsNh+v8anxFGINNo1zJTeDndHxPdYRjfv8QNCE5u7b1HebIKdBKreoi9RWWBeezYkqGqEH2j5A20OXI3s2D+wDEqJHWJBUhV9tgF/cRR8By7cpqADMl2GcaIlpnl2bCHqVQMmeZ0XX7JSCFo6TO0Qskx8wguw6mIbREp5c3AYMaIE+xOwinsIpUKKGqoUOqNA95ke/Jkoi1+e1UHkSaEtSZujpiad17GxUQDvjfTbyq0E43Hy+LhCprYyz7bJ5uI65KEvgSfKhE8xLv4EA1JihDEUU3mqlJaZ1IH889ev8+fcXZ29fdngkWKMtlZ6/ulB1dsoTr4/jndJvbVjqESViKq7MArEpBGv68gs7ApjU/apk3eSJ/rkLo1QNHO+JJ3SMQZzcIY6jvkI6Mqsel9ilPzCSR3QFaz4cWVnUMrINLzwO4IjeghmzWmktX63ek1IVl64ePvyVV/lArROEjWu+qVjn2nt8jvRCoMsVJ8tBBFQNLRihj0a4YaMRyEe+ap9y1ZoPH409HXjjn5MH4v78Dz1O9lrN/7p/sP/Fp/wP/6L8r5y6AIzVehGx/wRyJKzCyZVKm4ogsF1QshI3pyU4LKGDNSKW3ijnIY7czMYcN9GYzpRAHI48WcDwQ2KgfLp8/8/cfx03VByYfm8gcP/9P3h6cLRfu/8HT77ofbr//6L7r0Lz1gPjdpxafNpOW3hZx4OoaIFskt/Ms3QZr5fOdRw6bxbhLZGHl/PimCM3wZ0JqSjZvU6DAxW+tqIVqaQvGYd5dHQoGUxM+pEy9YjJc6Gqy2+dVMSEsVNPTYbIjk7jtrPzH+eji7O/XXDkdBf6QN85+cq5g9s+wiGnHECXip2/mOjDAQ0zuz2PFsRppZm803e8LY93QXHs+s4vv2xrYFfFMa5V4kBJxzssHPH+DSPxtUA3WS8WRvLv4VEQE+OXXcDthNrY3fWDIouXAMwbrCbN8sXzV389V9Mc5BChJcOPnat+erx1bNJkDk/LE8YL58TqE4sioo3BEPPCIfCkIgc15nlU+jtdLGh1BsQIzIYQEuihQvYRBihWI9j735yF8C/9vaCA8cuclxLdB/Mwp5++CZZzLMXhdErFxztK3hKswK3dgZOhrQyryxmCqzktaEXHsGml/YrD7iIcRwvZsnK5TTiovffv88/3LjvOrkMP80VMZb0Ocj/4nGuz78w55+qMhTDBgnXqcGhKfLEPoY0zScjWRbmNF6dfvzj7l+3jjtEhnGYZsYq4Vt6WfeKY1bRL5WwJzS/DlVdgdN7dJFSkv1cE6jsN0Hy3lrxvraioBgB2+vYYigBFVl9HPeksQ2f2YINJhNgt/HDCI5lsuywP7R6k9r6/8a1b9cPZ6bfPX33//+SGzPc784PO/Elnfti2LXOMcR4U4eWrEIre9AUU7t+EuQiod2kX6I83/9jV2qctsVbq5dnFqVqlyuqwMxPkwyU04Kjb7QvFE+OIiWDvhh3+usrSVZQVtxUYAQMuL6rdXJZB8p2tP9FtYKUqS6EhMFJVSrjr//E/nNeswwiuotvcW/r6+v7ZedLznaWEvzH1yxV5wlof6B1kiBxsawtOABs8yKLFySRM0iSehAuaXRn/rYgL6IDN2/xbQRakWOEbBQDZcUwDferwL86Ei+ms4Tx1HNg3Wu3oL2eLiH/jMZZLKmO1ocmTdLT7lRt5z37N9yvn76l1/u45XtWDtFEnieVlI4IZXo6T3DcBRXPtpaiVnoN+MuyUoUET9WqRepPiQ0fiRBubGMhUqBhZJCxpuUlC1DGGsxK2GiNS7V2m1OJYCeiZtrgJiZNeE7bR3xEpgr8wdKAuyrhCng6IK3Iv3zFZCUAeKXkkB40/NmnnvBU7l+lAhZAm576OElTLgl2sV4vIM7Oq5nrqOGV6bCWvY7ppZUi3IL9NJqNwFZtsbLXIvG9+VCUdxyrjryKtQiAhJH6+jJTkmYcrNIBjQnsaM+CKLgTqUihsaPBY5NrintjrbNvNmtm2Zq/CNfSt8KtmDOhNh4jkGDz5qmajrGRRZs59mYx2VpxZHTrzWFLp3JWj3OhRHpvg+kgQMAZXnCHxs+tXu7HMX2rhzUT+LV4zyNySexWnGcQ80BmMv/77SBzMXRXmpZGK2Rq1FQNazl8tDnQ1hvY4UPV5awf9A9s0WTp5i5kvRZuBcESiDjDumfpW1KSItOP8hHACngpILG+Q8eLFDtYlhdt3R7fk7N7ptja7pZM/VQslAAmt0zMnd6ujXObVcalBINmzpyqo2Y8XfObttdEtjReNUbEB13jhb5x8Pe5q620CWTeQody/IbXU0pc1oLCz8+r0P0dv3r5+I2n2tCOucagptPJ/GuWc7EQ8OdzvCNqzkRLGgYTr4nagLD/7nHe+7vrglgd9SydQjHL6t2m6VBdAhEqSFyzkv0lUcD6o6UJ0aCrgIlrSVWqD/ZHz53ByFSSGyBzrPENJ6baPdJlXhgmHpEtlZG663Fd52uIkXvLYVdY29Wtf5XGrDeiM3QiX8QJ5oNloBMNDp0zklKllNBjYMkL79D9u317zt3DhfHN+7pjjbnXe3MjeZrOz8++ab/aaqfbsoblI+6pyCcX4wolzmvy/RmqeNdc411Eqpr6VRVUlUUUinWjKiG6XlkuoGfG8Rmeofx3nnGgWPJpJIDIzeVvUCMseuzSu61vO15Mj2WlyuYi6nH6F7l7OWYs4pc/9iXs0EceRWbgGXbHbnNPtcO/1HD57bUKSyhC1hJWahveUnFT0Wo8iwcGQQoT0oLXk/E2ps0yvOc1OSIAL1jvAIpLO560eOQdLpfbLKO80OTORyoaWZ0pZ5SDvplDCMdvW3H32mYEhdSst8TVSySsfuklP61fpaa96mY7aL9NLqWAnWifmwD4LWA3ZNRi622Nkm/E4Y0OiAUO/4abEHl88lfRt9RMv5GFohS7/KR17Y0t9WU9TctwEvUjWrilD0JVMHYZqEPzNApdWwZKtCkKhX5pQwJfWQEKWo8EaMJUUXYeLNWaghFrKYFITxhJNn3bACwfW3ildcoX6rfm5dSTHqQ//vYMK0hWXIg6rjymDLpfIqvQNxN6iNjLF/N3DLBhxj+Kq3EpUujL7gko/YJTHKsxEucZi2KKKaQxMPpY+eHq7XAY2UoW/sv+g8q6T6alIqPqoA2FzePiG2aJr8gtwzAf6zlYgyVU+Ihp0JVYmCYYRLcJVToPeGuAB4gZ/U7OuRmADtiPh72yMJIjeqmZGR+zoPsKc8ws3YZYYP7VwsUyRYC6t3KPjMquYIksV8QG7oxWyCsOvIIqmksZJ0r66dW9xZGG2fuJUqQsW0Hp4dJU6JQ/WxDZgq1qwkU7wWkFGZwriSm6odcYjK8OlmaxTLYnSRMsVlYgKcYRR/7/olPxXR2UVjwXMI6oXjNeIW7TXq3NfsrYKwNeZ22gFFYJe3Do6YAXDchtfB47CsjxuMQFkTNBIXIdRQx8OttO3EADnePq9EEAd6CM430MEno4UwwvEdqy8RPimF4kpEbUu7G65WNTpPW6l4WHr/k4kkUT8UgdLmTrXSaNG34+moE23Cm0LuYC9fAwtrdIGw9f1YdR6WMWr+3USdTtO5e3Zk73ZMxuz+U14/uBReB4eaRXsfB9iVnv0MXi5FDZUorapoPuSQge4e/Q4tK1ZEOELxPC5gY/ZllS9DDgzDpQYhxnIUhyiqvi1+LomtlBrjiGk8V0ptbxkfGSSsQEaBGxY8MGteP7TdAnIsRZFPJ0sAkMRB3L6FGmCO494+y0IuIZfm9i0gsRulNOvAhC49TW75a20DETkdaPhwgrtdO+6Vbh/YfwJTXBMRRUyz93UbXAVHBt2tF2nxu1DQ+p0fiM5tbfneAeyLicnshwic9o3pJbfsnwGrsr6adtSFA6by8eav45jdBNt+2Hgs92iKm1pUrRQuk2sQYJb4bc2boN8u3lT3tKB1qvcP+w6AtEtm/KWlqGH8H8tXcUPS5qNo+hupdqOfxstpGmdLaSQldS+Qg1dhFdwzrSYzu15YtvIH6rNxI8vrK5ki6TblYfXyDwnL/yVM3bT1ZnMkS+aw40XuQqUkxvmuRoB1z2PYGw4WaynkSQmO6G7FDmvX734u7DgyEwKUQINjwlMoOc0vUIuVDMDIr3W4tCtDER1EjWMEYlCU8VWK782LxxL/DY6nWtEIf2NdM+/DPX/HvQNbSaiV0aixWHpWLgCifwoKme2Xiw0t1IOAb6xUZhU8b2Gs7VRfSO9WSFM6XG6kESBvJ3eBBJQTncL0YCz+kD0M1QOfgsBUjk8Hz2o00WecoQzHpaXL+k4+eqgF5yx2slTk8NaH8C4cO+lVr7sVamV8gJ+Ilh+J4Jlyl47bPwTvKG/VeRaLvhoGjM5unfFYGqPBcnJ5R7yFgL97pVVc/bqnj7C0r0km3gltIuAXoxjJ+fAqzqZzf6xDm42dfaQElJV3Izu8sEuV9wdboKfVpcliLy6YapKn+mfVhHf9J8J3iGaTN/5AiQ0mlXRnPC1Slc16Lh+zb9JECGLW0qVSjgo3xi2JtmKFr+KsgrhpSO/aJYP0VjRIrBuC6dK3tke9BazHFiwqSW07fwBaVNduy1A6QeGOxxZ72bgThbxShLVutqj8Fb9vYmnvAX7B1CbugKvYFNO9A9ovjlRzwBmUFajKWusthOGCYJ3uX36nI5STj3rJDmu3wil7VR4/XA8hjAHzXFbMLZDwx8nlQoHNeg8bOwaz+XPJ+1ksYSIlXEQnBoRQhox2asosnomUxZgsesNP9jDZTlWVoLQTsrXYHx0qJwteQlBMkgnnm/S+fnNKMtV5ZyrcYOKOAIsIfgjLaO/H5cJA4RUqhND7q+mNv/ITpnSZEnOzdIFtFuMtiwP0QUjAZWnahpcLgjHuJ8xgKEdvopuTxbhcjwNnRXtvXWWlpyPoRIIE+nr40TaHPS7R71hWxyHxbTppfGgp8Zvoogtktf/5LrxT7H/FjP9f1YfD9h/P/niqO7/0Ts4/OT/8a+0/+7X9KBdWAERMID/oXfu68QnxGiwLPr8/O13HMRZnFPZck85qkpG+RXMuhhS6izxBBnX40U8cZ6/Qb5n9jkheppo6knhzNOVwMyuqV6xA7/8R7yqxE1BPpIOgb3JVUTf81yZhbAJFuhEIulApvyDvosx+LxYLqQ008ZMP1y8fPGGS34va/J3bOL4Mv1HTLzO3tOgh4VZEkaA1uDYOecQmj9GYxXvCNGuj53PYbC38N0dyLlGF39/w/a9IiTbaw14XCv7sFw0ijDdxrvhdSgcUaN69zZs1i/Sloa7OVRyKsr36A1vs7c9xmFp6qbKcsn2ozPqlPtN58LxiEuKQqrz7atzWv5xnIDTJ8rs4sW5yqNA5yaeEY/O6DHN4ks2EoDbI0zzTLa8lpTTqNNxsHcdJ4YFANuMG07OIpkb6ajtVzXjp19TXr8jblK+csOIomR6qQYDGRF+A9LOF4EEuBgp5lWH7lQxnbmZqg0aR+GQlaxHmqMdKerhbDkwwcqE0cQgmzi9GYuQKQpcLT2+8np7Hm6iRJWk9fDVd70a7XEN0ZgOBYrJBzdZuBpJFx4vG4f21bt4IjHCUgQz0xHDRtZq5I1eWuJTVOkRHVhJ1iiqmalxMVVSlT0rAKUzC4keYrdSrP0lQb/1eJSFN7BHLE+3lCOaCdSm472CSJa9LFqlEAPlcAVGvmKphUCjWhuHFzxOeBWatFiJXBI2CC2zQ4r9o2TU0accCn0b4IHWl1DaGJy2OvNWgV5ZnaynEYazHD9u/M2NHiuXlHayPAZzwnLOEzmQOPucM2VVCee958r+DXcs5TS95MPT4SmLD+nX4GDI0m+sm9uvk4wzlze+v7e3dQH37tBKb7iRL/v6yxN82d3bFWtFlBz2hz6H7fo+Ln5Yj3mrWE4ntjhKH4vM1CCC2fStMXQa6gGW0bNLDuuTwf7bXDhsrk8cGVW9uUM51S6E3u7vNH/qb7P3lhp8eRYsp9aUcSbzmBj0W0xPoX0Wp9KpMy84HvXmuzaxXm69Bv4w2vZKJKpme/5XAuTgT0tUkxe3ElssScvCIloSiVFIrsdrlnjESMbABZMwIVzldmz5bLQc0z0U7pOtW7kXTvs0ja9dZhhE68zRfBl1qdQomVFCSzxZo/FVrldaMy3qzFlKl0zZysVcLQmvRULMNdku4ud1KmOf7/O/B/zvE/73kP99yv8e8b+q3Yxv15SnM9VzaaCq+zCROqisSaI9zutCKoBKNsdWUJkN6fg7lCLqqzJcMJEY2WrhhBMTuWzrLkmKLCGkgGCkytQ4LoZRddn6KDTIj1rqdbScSGSOFfQlseclg0kRXirsTN86DoLr2qmeQh1nTh5UEiyGlwat4cj1rTEqQVwNKaiX+HYqYUh1KnUhjWRDVK9g+dwqqmQXk7CSgw6IRgq0Q0mZIE3B3EbgIwHAtrAaB/eyL4OU7y1PVYgw+goTRw53wCea42DjG/H+N2kmIc4LotrpTJdt6gK7YbHLDOvZ19tROnvesKdLaIVp0ikpBv2nvd6wfSVD1+4H1l4mpPMIGz6gBrmUj2BLI6JVbLt2pp15Q4ZunxeGHn1zWYy8x+Srso4pPagc0mpo33tPIedLhQeLVdZ19v2POpnVoFltC6pWsKlOd7XBvutqVMg1CVMoHwLPb4lzxlBCr415p8chnPr7B72hb2jfsE53PmavrEHPK6lLHzuB+ZbRo+t+FbqZhFKSmaxltnxkKnP4DYcGAkp1ZKbVA1MehX7LKajuet8C4gBp0+Otr4TmAtGm6qFNm3F3ayutC1veqM9zqh2ekKE08YoPmmEq2Pw0i5DNzcvcgfO+eJ+9n72/Hn6OnXaQYvADpzWrVnT+8j5xkPAFKyh1bHLD1Huf3D3pbKSeqWlySsqYRL6bTm+RRI1QFAefhrhXjTFi81R+WAapL8MtmjD+dVh9zLTgiYO2Qvi6eZyeTaxdyxs5jfAbsgaWLS+JTshzIly8/SPncyl/efq30Y9fP784Z4qYx4OoxP+IV8rio+XtSlWaJ1NLNX6wLY69iV+P6bbFpb8vHj09o1H0t4TrAj6OJtY4JUy9teIE4TgkMZGPnKK6jSfjuar4XtXesdx00rnRulUrN/lV2VPf7ASmf4yAj3h/UFYY2ln+1LkSLQDaUnbL6ggppYBY/E6AXdXZWapDSwdgMqfzyDY8UXHiDd7fvO8OP0eOGq6v81tS5ed8kKy3xu6fGWH+76+Gn+sGBu/d3eFf7GbQ+aB/2PvyaKiaEZ8+EGfIu5ql65W3XyowONBtI+m7qdeRyapof2W5ek+YjnUx6z5zd6wY6bJMNBTdzwTyOuxWfuIqp9+qq9qLNL1ar6qx0e0GVCdtrSgnyqgQ9nYyu6wLZCZrRExOWaDCdSo+fpzJRUkRQek8VbiAPRyhXX+0A6RJuD4q061zt9VE66uGIAm5NIzXJY+WW/dbstWx2JQrw1zl7D/P3v6dRZ8eiyFyLUgsL42WJK2CnF5bRoZxB0jgh1aykTRBtAUjk3tA3FVPxuUJ786nGIz7546HhFz0dyV6Yz426rs6PO59qUhoOPX0R5KHRMWWPblz3yHlyumlRP97d0owXhKraPPfPYgxO/xtGWZXHPyNf7FwulMXjB7/fNILvux8tvcZf3vqdn5tIu5GYpe+AOmOo+GvGWP3hU4N04fpc/fdeSeSEeCku6UIlEPdIr6gu6mHZ2b/Vl6o9lwsj48czjLw4Pz8hYSIbAngyN2oVBjHbe6Zs6bUa0v4xWhTVWpWXGeJ4HuCPBZPEIL8Se8J/vkC/zzTfl9VJPxCuavXOQ26SS3SLSb/+JJtb8c/rk1Wx/6oy1aEWEDdDrrb2eK3amUINqDG8b66A3TY+G7VTq+iRqma6H1LxxcGOcTWwiCf9SxwPAAGT2GzppUtPz6/+OH1uwuqpy30LIc5yGmA1MPSEUEoRNTRlo8BUSd5QegPKTMA1LTpQyiHpWKfp4QgBBtE/rP3Ut21PS0Jy7nx0zfP88BRcqRdyM52RboJhU9FgsZOfVqKhjBh8MmA4c9t4DyfKZ8/pI9lt0DOJQEJIhzr8KwyOl4mmAXmlutkx0GC9IYVEZAgLc0/yxnuo20CP8ah9lF294/wlav6yLGKBaoGti7uMeEmNvl+1YhOPX7Qkn+rsZ7YI2811mua5mk54wqjPeyJewId3nVi7E/lTjVs/X6V39+hMtirXNSqrV7TLo8ICEBqsV6xXelAjFTtv31eU09M7hq0yn1edQJTjZiferC0DdqojxmQmJN0DKhg2AybgOuOMHvLVVFSMgc16GqDPp1XuUaGzQhWWaPH8dVe7xh7z/f9h1VJNewAaXdPhOV6iFTU4wLq2fm3E2O92K9QToAmymEW6AkpkGgNEOAlIDBAhO9cucs6+SLM5z40LlDlGvthApvE0bbSA/aKl7aTHpcIPyhhDzAGKAuMjzBNpSPnKJpW9ZHSpUAjV+2Y5qShmmnBSQbvMS9xD7fKyQEMp6pULccuIkBotrhV1tiyHV9hO3rtCc4fMvvjhNF3Vmsb9UvCrjPHbrtg6hzZvBbsH0l/N20jlBXAkWAuFb/srLalmtz/uJGvk3y9WrHFlInEwV3u3nFnm13HE6MuAp3dRXxl3MBtu67jCgqqGGplylpdv+a3rkVz7pY3rWKmT5qyjQZImSqywljRPYEFnVjRNU9AM/tcmSnNIpps9k5xJUqF+tDqWiErGvFDQDlu7KY9m9DS9hxGmfyoHiUWirQKdgFrVmHm779H/s5vdC3W59p4FltXokxDOVJIsJQUrJOrhHZOrYcyDbQsA41h4E7lWhj/qb02Ew+2+/gcBiEMIDxzgfg6uX/md9AGvnD8dAIaCljYTC7ME0S/VwuEvvoQzCK2+FguHh/fWVzUlehQC3GpKWyyf6y8jVjyPbTFvVSDS5tiXnCiHwKJR9Xi8iOParW1LLjV/ah8TKvytM36vkrX1EAPYgoqh2BW83Kww8GwkStTQnJBEgpl+QeRsTeh2Hob56MOG5rRsL4VyK9tgCm4u7/HxkRam0wnX7CutgHAFPplcMQ17UtFA3CnneILsByK9l1vWruHuI5f9gXFtCW9rDmt8bdtjuwH7Y7sbEOmAnXwGbsBwBD/KQDoikM7exZZAUm6ZcSYhhv6TmkRrM4um4/piHfu+4wl0aXsX06wFSaAp6RncNzmQVjO7yumJ+GWXEL+nZoTIghS+jLoU9Xh8a9zSNupWeB+Mnr99Pn0+fT59Pn0+fT59Pn0+fT59Pn0+fT59Pn0+fT59Pn0+fT59Pn0+W/w+T9jSYW3ABgBAA=="
TS = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
LOGFILE = LOGS / f"web_tool_restore_{TS}.log"

def log(m):
    line = f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%S}Z {m}"; print(line, flush=True)
    with open(LOGFILE, "a", encoding="utf-8") as f: f.write(line + "\n")
def fail(m): log("FAILED: " + m); log("RESULT: FAILED (nothing was deleted except an explicitly requested reinstall)"); sys.exit(1)
def gb(n): return f"{n/1e9:,.2f} GB"

def run(cmd, env=None, timeout=1800, tag="cmd"):
    e = dict(os.environ); e.update(env or {}); e["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"; e["PYTHONUNBUFFERED"] = "1"
    p = subprocess.Popen(cmd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace")
    t0 = time.time(); last = []
    try:
        for line in p.stdout:
            line = line.rstrip()
            if line: log(f"  [{tag}] {line[:200]}"); last.append(line)
            if time.time() - t0 > timeout: p.kill(); log(f"  [{tag}] timeout after {timeout}s"); break
    finally: p.wait()
    return p.returncode, "\n".join(last[-30:])

PWENV = {"PYTHONPATH": str(PYLIBS), "PLAYWRIGHT_BROWSERS_PATH": str(BROWSERS)}
def playwright_ok():
    r = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(PYLIBS)!r}); import playwright, importlib.metadata as m; print(m.version('playwright'))"],
                       capture_output=True, text=True); return (r.stdout.strip() if r.returncode == 0 else None)
def chromium_dirs(): return sorted(p.name for p in BROWSERS.glob("chromium*")) if BROWSERS.exists() else []

SMOKE = """
import sys, os
sys.path.insert(0, %r); os.environ['PLAYWRIGHT_BROWSERS_PATH'] = %r
from playwright.sync_api import sync_playwright
args = ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu']
with sync_playwright() as p:
    b = p.chromium.launch(headless=True, args=args, timeout=60000)
    pg = b.new_page(); pg.set_content('<html><title>smoke</title><body><h1>hello</h1><script>document.body.append(String(6*7))</script></body></html>')
    txt = pg.evaluate('document.body.innerText'); ver = b.version; b.close()
print('SMOKE_OK', ver, repr(txt))
""" % (str(PYLIBS), str(BROWSERS))

def smoke():
    r = subprocess.run([sys.executable, "-I", "-c", SMOKE], capture_output=True, text=True, timeout=150)
    out = (r.stdout + r.stderr).strip()
    return ("SMOKE_OK" in r.stdout and "42" in r.stdout), out[-700:]

def payload_files():
    raw = base64.b64decode(PAYLOAD_B64)
    if hashlib.sha256(raw).hexdigest() != PAYLOAD_SHA256: fail("embedded gateway payload is corrupted (SHA-256 mismatch); re-paste this cell")
    out = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as t:
        for m in t.getmembers():
            if m.isfile() and ".." not in m.name and not m.name.startswith("/"): out[m.name] = t.extractfile(m).read()
    return out

def fix_exec_bits():
    """A restored /kaggle/working snapshot can lose the executable bit (seen: 'Permission denied' on playwright/driver/node). Idempotent: touches only
    files that are real ELF programs or #! scripts inside playwright/driver and the browsers dir, are not shared libraries, and are not executable yet."""
    changed = []
    for root in (PYLIBS / "playwright" / "driver", BROWSERS):
        if not root.exists(): continue
        for dp, _dn, fns in os.walk(root):
            for fn in fns:
                p = pathlib.Path(dp) / fn
                if p.is_symlink() or ".so" in fn or not p.is_file(): continue
                try:
                    with open(p, "rb") as fh: head = fh.read(4)
                except OSError: continue
                if (head == b"\x7fELF" or head[:2] == b"#!") and not os.access(p, os.X_OK):
                    try: os.chmod(p, (p.stat().st_mode & 0o7777) | 0o755); changed.append(str(p.relative_to(WT)))
                    except OSError as ex: log(f"could not chmod {p}: {ex}")
    log(f"executable bits: fixed {len(changed)} file(s)" + (": " + ", ".join(changed[:6]) + (" ..." if len(changed) > 6 else "") if changed else " (already fine)"))
    return changed

def main():
    log(f"=== WEB TOOL RESTORE  (log {LOGFILE}) ===  CHECK_ONLY={CHECK_ONLY} REINSTALL_BROWSER={REINSTALL_BROWSER} python={sys.version.split()[0]}")
    if not pathlib.Path("/kaggle/working").exists(): fail("/kaggle/working does not exist - is this a Kaggle session?")
    free = shutil.disk_usage("/kaggle/working").free; log(f"/kaggle/working free {gb(free)}")
    pw, cr = playwright_ok(), chromium_dirs(); files = payload_files()
    have = {}
    for n in files:
        f = GATEWAY / n
        have[n] = f.exists() and hashlib.sha256(f.read_bytes()).hexdigest() == hashlib.sha256(files[n]).hexdigest()
    gw_ok = all(have.values()) and GATEWAY.exists()
    log(f"gateway source: {'up to date' if gw_ok else 'needs (re)write'} ({len(files)} files)   playwright: {pw or 'not installed'}   chromium: {cr or 'not installed'}")
    log(f"STRATA key file present: {pathlib.Path('/kaggle/temp/strata-home/state/api_key').exists()}   STRATA server up: {subprocess.run(['sh','-c','ss -ltn | grep -c 127.0.0.1:8080'], capture_output=True, text=True).stdout.strip() != '0'}")
    if CHECK_ONLY: log("CHECK_ONLY done: nothing changed"); log("RESULT: CHECK_ONLY done"); return
    need = 0 if (pw and cr and not REINSTALL_BROWSER) else 1.8e9
    if free < need + MIN_FREE_GB * 1e9: fail(f"not enough free space: need about {gb(need + MIN_FREE_GB*1e9)}, have {gb(free)}")
    WT.mkdir(parents=True, exist_ok=True)
    # 1. gateway source (back up whatever is there before replacing)
    if not gw_ok:
        if GATEWAY.exists() and any(GATEWAY.iterdir()):
            bk = WT / "gateway_backups"; bk.mkdir(exist_ok=True); dst = bk / f"gateway_{TS}"; shutil.copytree(GATEWAY, dst, ignore=shutil.ignore_patterns("__pycache__")); log(f"previous gateway copy backed up to {dst}")
        for n, data in files.items():
            f = GATEWAY / n; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(data)
        log(f"gateway source written: {GATEWAY} ({len(files)} files)")
    cfg = WT / "config.json"
    if not cfg.exists(): cfg.write_text(json.dumps({"port": 8090, "upstream": "http://127.0.0.1:8080"}, indent=1)); log(f"default config written: {cfg} (edit to change limits)")
    # 2. Playwright package
    if REINSTALL_BROWSER:
        for d in (PYLIBS, BROWSERS): shutil.rmtree(d, ignore_errors=True)
        pw, cr = None, []
    if not pw:
        log("installing Playwright (pip --target, persisted in /kaggle/working/web_tool/pylibs) ...")
        rc, tail = run([sys.executable, "-m", "pip", "install", "--no-warn-script-location", "--target", str(PYLIBS), "playwright"], tag="pip")
        pw = playwright_ok()
        if rc != 0 or not pw: fail(f"pip install playwright failed (exit {rc}). Last output: {tail[-300:]}")
    log(f"playwright {pw} ready")
    fix_exec_bits()      # before any `python -m playwright ...` call: the driver/node binary must be executable
    # 3. Chromium
    if not chromium_dirs():
        log("downloading headless Chromium (about 150-300 MB) ...")
        rc, tail = run([sys.executable, "-m", "playwright", "install", "chromium"], env=PWENV, tag="chromium", timeout=1500)
        if rc != 0 or not chromium_dirs(): fail(f"playwright install chromium failed (exit {rc}). Last output: {tail[-300:]}")
    fix_exec_bits()
    log(f"chromium present: {chromium_dirs()}  size {gb(sum(f.stat().st_size for f in BROWSERS.rglob('*') if f.is_file()))}")
    # 4+5. smoke test, installing Linux libraries only if needed
    ok, out = smoke()
    if not ok:
        log("smoke test failed on the first try: " + out.replace("\n", " | ")[:400])
        log("installing the Linux libraries Chromium needs (playwright install-deps chromium; apt, about 1-2 min) ...")
        rc, tail = run([sys.executable, "-m", "playwright", "install-deps", "chromium"], env=PWENV, tag="apt", timeout=1500)
        if rc != 0: log(f"install-deps exited {rc}: {tail[-300:]}")
        fix_exec_bits(); ok, out = smoke()
    if not ok: fail("headless Chromium still does not start: " + out.replace("\n", " | ")[:500])
    log("smoke test: " + out.splitlines()[-1][:200])
    (WT / "restore_manifest.json").write_text(json.dumps({"restored_utc": TS, "playwright": pw, "chromium_dirs": chromium_dirs(), "payload_sha256": PAYLOAD_SHA256, "files": sorted(files)}, indent=1))
    log("RESULT: SUCCESS - web tools restored (Playwright + headless Chromium + gateway source). Next: start STRATA (cell2_start_server.py) then cell4_web_tool.py.")

try: main()
except SystemExit: raise
except Exception as e:
    import traceback; log("UNEXPECTED ERROR: " + traceback.format_exc()[-700:]); log("RESULT: FAILED"); sys.exit(1)
'''

def read_status():
    try: return json.loads(STATUS.read_text())
    except Exception: return {}

def alive(pid):
    try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except Exception: return False

def show(st):
    print(f"status: {st.get('state')}  pid={st.get('pid')}  started={st.get('started_utc')}  finished={st.get('finished_utc')}  exit={st.get('exit_code')}")
    print(f"log:    {st.get('log')}")

old = read_status()
if old.get("state") in ("starting", "running") and old.get("pid") and alive(old["pid"]):
    print("A web-tool restore worker is ALREADY running; not starting another."); show(old)
    print("follow it with:  !tail -f /kaggle/working/logs/web_tool_restore_latest.log")
else:
    body = WORKER_SRC
    for name, val in CFG.items():
        body, n = re.subn(rf"^{name}\s*=\s*[^#\n]*", lambda m, n_=name, v_=val: f"{n_} = {v_!r}", body, count=1, flags=re.M)
        assert n == 1, f"could not inject {name}"
    WORKER.write_text(body)
    WRAPPER.write_text(f'''
import json, subprocess, sys, datetime, os
S = {str(STATUS)!r}
def put(**k):
    d = json.load(open(S)) if os.path.exists(S) else {{}}
    d.update(k); json.dump(d, open(S, "w"), indent=1)
put(state="running", pid=os.getpid(), started_utc={TS!r}, finished_utc=None, exit_code=None, log={str(OUT)!r})
rc = subprocess.run([sys.executable, "-I", {str(WORKER)!r}], stdout=open({str(OUT)!r}, "ab"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
txt = open({str(OUT)!r}, errors="replace").read()
state = ("success" if "RESULT: SUCCESS" in txt else "check_only" if "CHECK_ONLY done" in txt else "failed")
put(state=state, exit_code=rc, finished_utc=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
''')
    STATUS.write_text(json.dumps(dict(state="starting", pid=None, started_utc=TS, log=str(OUT))))
    p = subprocess.Popen([sys.executable, "-I", str(WRAPPER)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    try:
        if LATEST.is_symlink() or LATEST.exists(): LATEST.unlink()
        LATEST.symlink_to(OUT)
    except Exception: pass
    print(f"Web-tool restore started in the background (launcher pid {p.pid}). This cell is free; you can run other cells.")
    print(f"  follow:  !tail -f {LATEST}      status: re-run this cell, or  !cat {STATUS}")
    print("  first run downloads Playwright + Chromium (about 1-3 min); later sessions only restore missing Linux libraries (about 1-2 min).")
    t0 = time.time()
    while WAIT_FOR_RESULT_S and time.time() - t0 < WAIT_FOR_RESULT_S and read_status().get("state") in ("starting", "running"): time.sleep(2)
    if WAIT_FOR_RESULT_S:
        show(read_status()); print(OUT.read_text(errors="replace")[-2500:] if OUT.exists() else "")
