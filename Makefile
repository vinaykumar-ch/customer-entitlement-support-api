.PHONY: run up down logs test unit contract fuzz postman evals token mcp mcp-smoke reset

COMPOSE = docker compose
RUN_TOOL = $(COMPOSE) run --rm --no-deps api

run up:            ## build + start mocks, receiver and the API on :8080
	$(COMPOSE) up --build -d --wait mocks receiver api
	@echo "API docs : http://localhost:8080/docs"
	@echo "Contract : http://localhost:8080/openapi.yaml"
	@echo "Token    : make token PERSONA=support_agent"

down:              ## stop everything and drop the platform DB volume
	$(COMPOSE) down -v

logs:
	$(COMPOSE) logs -f api receiver

test:              ## unit + integration + contract tests + MCP evals (in-process, no running stack needed)
	$(COMPOSE) build api
	$(RUN_TOOL) pytest -q tests mcp/evals

unit:
	$(RUN_TOOL) pytest -q tests/unit

contract:
	$(RUN_TOOL) pytest -q tests/contract

fuzz:              ## property-based contract fuzzing of the RUNNING api with schemathesis
	$(COMPOSE) run --rm api sh -c 'schemathesis run --experimental=openapi-3.1 /app/openapi.yaml --base-url http://api:8080 \
	  -H "Authorization: Bearer $$(python scripts/mint_token.py --persona fuzzer)" \
	  --checks not_a_server_error,status_code_conformance,content_type_conformance,response_schema_conformance \
	  --hypothesis-max-examples 25 --exclude-path-regex "subscriptions"'

postman:           ## run the Postman collection headless (newman) against the running stack
	docker run --rm --network ai_assignment_default -v $(PWD)/postman:/etc/newman postman/newman:6-alpine \
	  run collection.json -e environment.json --env-var baseUrl=http://api:8080 \
	  --env-var mocksUrl=http://mocks:9000 --env-var receiverUrl=http://receiver:9100 --reporters cli

evals:             ## MCP tool-level evals (golden question, injection, HITL, redaction, ...)
	$(RUN_TOOL) pytest -q mcp/evals -v

PERSONA ?= support_agent
AGENT ?=
token:             ## mint a dev JWT: make token PERSONA=finance_analyst [AGENT=support-copilot]
	@python3 scripts/mint_token.py --persona $(PERSONA) $(if $(AGENT),--agent $(AGENT),)

mcp:               ## run the MCP server over stdio (normally Claude Code launches it)
	./mcp/run_mcp.sh

mcp-smoke:         ## drive the MCP server over real stdio (no LLM): handshake, tools, golden question
	@mkdir -p logs
	PLATFORM_USER_TOKEN="$$(python3 scripts/mint_token.py --persona support_agent --agent support-copilot)" \
	  $(COMPOSE) run --rm -T -e PLATFORM_USER_TOKEN mcp python mcp/demo/stdio_smoke.py 2>/dev/null | tail -3

reset:             ## reset mock upstream data + injected faults
	curl -s -X POST localhost:9000/admin/reset; echo
