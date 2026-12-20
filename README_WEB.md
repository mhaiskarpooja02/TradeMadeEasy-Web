# TradeMadeEasy Web UI migration

Seven separate Jinja2 pages have been generated from the seven Tkinter screen/window modules. The original source modules are preserved under app/. The forms are intentionally disabled until their original handlers are connected and verified. Trading engine, scheduler and live order execution are not started or exposed. Run `py -m pip install -r requirements-web.txt` then `run_web.bat`.
