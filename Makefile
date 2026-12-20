.PHONY: test test-go test-python test-node test-java test-php test-dotnet build all

all: test

test: test-go test-python test-node test-java test-php test-dotnet

test-go:
	cd go && go test -v ./...

test-python:
	cd python && .venv/bin/pytest -v

test-node:
	cd node && npm test

test-java:
	cd java && bash selftest.sh

test-php:
	cd php && php -l bin/oumv-php && bash selftest.sh

test-dotnet:
	cd dotnet && dotnet test tests/TokenSafe.Oumv.Tests/TokenSafe.Oumv.Tests.csproj --no-restore

build:
	cd go && go build ./...
