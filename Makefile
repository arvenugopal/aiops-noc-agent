.PHONY: install test lint demo benchmark cost render lambda-zip image tf-validate

install:
	pip install -e ".[dev,aws]"

test:
	pytest --cov --cov-report=term-missing

lint:
	ruff check src tests scripts
	ruff format --check src tests scripts
	mypy

demo:
	noc demo --extra-days 2 --out reports/demo.json

benchmark:
	noc train --registry registry --approve-as ops.lead@example.com
	noc benchmark --registry registry --days 20 > reports/benchmark.json

cost:
	noc cost

render:
	noc render-pipeline

# Lambda package: the library plus its runtime dependencies, built for arm64 Lambda.
lambda-zip:
	rm -rf build/lambda && mkdir -p build/lambda
	pip install --target build/lambda --platform manylinux2014_aarch64 --only-binary=:all: --python-version 3.12 .
	cd build/lambda && zip -qr ../lambda.zip .

image:
	docker buildx build --platform linux/arm64 -t noc-aiops-agent:local .

tf-validate:
	cd infra/terraform && terraform fmt -check -recursive && terraform init -backend=false && terraform validate
