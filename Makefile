# LLM Code and Review Tools - Makefile
#
# Targets:
#   make install   - Install all tools (jira, gerrit-cli, ...)
#   make configure - Set up the credentials the tools need
#   make status    - Show which tools have credentials configured
#   make uninstall - Uninstall all tools
#   make release   - Preview origin/main, confirm, push the request tag
#                    (STEPS="pkg:major", VERSION=X.Y.Z optional)
#   make release-preview - Show package versions and notes for VERSION=X.Y.Z
#                          (STEPS="pkg:major pkg2:major"; the rest: minor)
#   make test      - Run the installer tests
#   make unit-test - Run every tool's offline test suite
#   make help      - Show this help
#

.PHONY: install configure status uninstall release release-preview test unit-test help

help:
	@echo "LLM Code and Review Tools"
	@echo ""
	@echo "Usage:"
	@echo "  make install    Install all tools (jira, gerrit-cli, ...)"
	@echo "  make configure  Set up the credentials the tools need"
	@echo "  make status     Show which tools have credentials configured"
	@echo "  make uninstall  Uninstall all tools"
	@echo "  make release [VERSION=X.Y.Z] [STEPS=\"pkg:major\"]  Preview origin/main and push its request tag"
	@echo "  make release-preview VERSION=X.Y.Z   Preview the release of HEAD"
	@echo "  make test       Run the installer tests"
	@echo "  make unit-test  Run every tool's offline test suite"
	@echo "  make help       Show this help"
	@echo ""

install:
	@./install.sh

configure:
	@./install.sh --configure

status:
	@./install.sh --status

uninstall:
	@./install.sh --uninstall

release:
	@PYTHON="$(PYTHON)" STEPS="$(STEPS)" VERSION="$(VERSION)" scripts/request_release.sh

release-preview:
	@$(PYTHON) scripts/release.py "$(VERSION)" $(foreach s,$(STEPS),--step=$(s))

test:
	@./test_install.sh

# One pytest process per tool: every tool keeps its tests in a package
# named "tests", and a single process imports them under the same names.
TEST_DIRS = llm_tool_common jira_tool gerrit_cli maloo_tool jenkins_tool \
	janitor_tool lreview lustre_crash patch_shepherd gerrit_dashboard pw_cli \
	release_priority patchmap scripts
PYTHON ?= $(if $(wildcard .venv/bin/python),$(CURDIR)/.venv/bin/python,python3)

unit-test:
	@status=0; for d in $(TEST_DIRS); do \
		echo "== $$d"; \
		(cd $$d && $(PYTHON) -m pytest -q -m 'not integration') || status=1; \
	done; exit $$status
