# One image for the AgentCore runtime and the SageMaker pipeline steps.
# AgentCore Runtime runs arm64 containers; build with: docker buildx build --platform linux/arm64 .
FROM public.ecr.aws/docker/library/python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[aws]" bedrock-agentcore

FROM public.ecr.aws/docker/library/python:3.12-slim
RUN useradd --create-home --uid 10001 noc
COPY --from=build /install /usr/local
USER noc
WORKDIR /home/noc
ENV PYTHONUNBUFFERED=1 NOC_REASONER=bedrock
EXPOSE 8080
HEALTHCHECK CMD python -c "import aiops_noc" || exit 1
CMD ["python", "-m", "aiops_noc.aws.runtime_app"]
