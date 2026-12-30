variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type    = string
  default = "staging"

  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production"
  }
}

variable "image_tag" {
  type        = string
  description = "Immutable container tag, normally the Git commit SHA."
}

variable "certificate_arn" {
  type        = string
  description = "ACM certificate ARN for the public HTTPS listener."
}

variable "desired_count" {
  type    = number
  default = 2
}

variable "database_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "alarm_topic_arn" {
  type        = string
  default     = null
  nullable    = true
  description = "Optional SNS topic ARN for CloudWatch alarm notifications."
}

variable "agent_llm_provider" {
  type        = string
  default     = "auto"
  description = "Agent language model: auto, gemini, anthropic, or off."

  validation {
    condition     = contains(["auto", "gemini", "anthropic", "off"], var.agent_llm_provider)
    error_message = "agent_llm_provider must be auto, gemini, anthropic, or off"
  }
}

variable "embedding_provider" {
  type        = string
  default     = "local"
  description = "Vector embeddings: local (word hashing), gemini, or openai (semantic)."

  validation {
    condition     = contains(["local", "gemini", "openai"], var.embedding_provider)
    error_message = "embedding_provider must be local, gemini, or openai"
  }
}

variable "chroma_image" {
  type        = string
  default     = "chromadb/rust-frontend-service-oss@sha256:ab4270f868cb4a28d78f6bc399b9ea3c82efae56d8c11ccde45e972ab6c7d73e"
  description = "Digest-pinned Chroma image. Use an ECR build of Dockerfile.chroma to include OS security updates."
}
