"""Os testes AO VIVO do cache (run_live_cache.py) exigem o engine de verdade: o pytest do orquestrador NUNCA os coleta.

`python3 -m pytest tests` (e `pytest tests/live_cache`) ignoram esta pasta: `collect_ignore` vale para tudo o que nao e
dado explicitamente na linha de comando. Os testes unitarios OFFLINE dos helpers (test_lc_lib.py: parsers, banco/log
sinteticos, --dry-run, e a suite inteira contra o modelo offline lc_sim.py) rodam so quando pedidos pelo nome:

    cd ~/strata/orquestrator && python3 -m pytest -q tests/live_cache/test_lc_lib.py
"""
collect_ignore = ["test_lc_lib.py", "run_live_cache.py", "lc_lib.py", "lc_scenarios.py", "lc_sim.py"]
