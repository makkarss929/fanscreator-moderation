Saved command output, one file per step, so before and after can be compared.

    docker compose run --rm api python -m pytest -q | tee evidence/01_broken_handler_tests.txt
