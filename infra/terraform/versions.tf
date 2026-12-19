terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 6.18.0"
    }
  }
  # Remote state: configure an S3 backend with locking per environment, e.g.
  # terraform init -backend-config=envs/sin1.backend.hcl
}

provider "aws" {
  region = var.region
  default_tags {
    tags = local.tags
  }
}
