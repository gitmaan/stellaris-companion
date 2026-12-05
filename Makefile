.PHONY: dev build build-python build-electron clean install lock lock-upgrade lock-check

# Development
dev:
	./dev.sh

# Install dependencies
install:
	pip install -c requirements/constraints.txt .
	cd electron && npm install
	cd electron/renderer && npm install

# Python dependency lock (requirements/constraints.txt). CI, the release build and
# `make install` install through it, so they all get the versions tested here.
LOCK_CMD = uv pip compile pyproject.toml requirements/build.in --extra dev --universal \
	--python-version 3.10 --no-header -q -o requirements/constraints.txt

# Re-resolve after editing dependencies in pyproject.toml; keeps existing pins.
lock:
	$(LOCK_CMD)

# Move every dependency to its newest allowed version. Run the tests after.
lock-upgrade:
	$(LOCK_CMD) --upgrade

# Fail if requirements/constraints.txt is out of date with pyproject.toml.
lock-check:
	@cp requirements/constraints.txt requirements/.constraints.check.txt
	@uv pip compile pyproject.toml requirements/build.in --extra dev --universal \
		--python-version 3.10 --no-header -q -o requirements/.constraints.check.txt
	@diff -u requirements/constraints.txt requirements/.constraints.check.txt \
		&& rm requirements/.constraints.check.txt \
		|| { rm requirements/.constraints.check.txt; echo "requirements/constraints.txt is out of date: run make lock"; exit 1; }

# Build everything
build: build-python build-electron

build-python:
	./scripts/build-python.sh

build-electron:
	./scripts/build-electron.sh

# Clean build artifacts
clean:
	rm -rf dist-python/
	rm -rf electron/dist/
	rm -rf electron/renderer/dist/

# Run just the Python backend
backend:
	@if [ -f .env ]; then export $$(grep -v '^#' .env | xargs); fi && \
	STELLARIS_API_TOKEN=dev-token-123 \
	STELLARIS_DB_PATH=./stellaris_history.db \
	python -m backend.electron_main

# Run just Electron (assumes backend running)
electron:
	cd electron && npm run dev
