# Private Chroma vector index. PostgreSQL remains the source of truth, so this
# single task can be replaced and reindexed without losing customer data.

locals {
  chroma_url = "http://chroma.${aws_service_discovery_private_dns_namespace.internal.name}:8000"
}

resource "aws_service_discovery_private_dns_namespace" "internal" {
  name = "supportsense-${var.environment}.internal"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "chroma" {
  name = "chroma"

  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.internal.id

    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_security_group" "chroma" {
  name_prefix = "supportsense-chroma-"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 8000
    to_port         = 8000
    protocol        = "tcp"
    security_groups = [aws_security_group.app.id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "chroma_storage" {
  name_prefix = "supportsense-chroma-storage-"
  vpc_id      = aws_vpc.main.id

  ingress {
    from_port       = 2049
    to_port         = 2049
    protocol        = "tcp"
    security_groups = [aws_security_group.chroma.id]
  }
}

resource "aws_efs_file_system" "chroma" {
  encrypted = true
}

resource "aws_efs_mount_target" "chroma" {
  count           = 2
  file_system_id  = aws_efs_file_system.chroma.id
  subnet_id       = aws_subnet.private[count.index].id
  security_groups = [aws_security_group.chroma_storage.id]
}

resource "aws_ecs_task_definition" "chroma" {
  family                   = "supportsense-chroma-${var.environment}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn

  volume {
    name = "chroma-data"

    efs_volume_configuration {
      file_system_id     = aws_efs_file_system.chroma.id
      transit_encryption = "ENABLED"
    }
  }

  container_definitions = jsonencode([
    {
      name         = "chroma"
      image        = var.chroma_image
      essential    = true
      portMappings = [{ containerPort = 8000, protocol = "tcp" }]
      mountPoints  = [{ sourceVolume = "chroma-data", containerPath = "/data" }]
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.api.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "chroma"
        }
      }
      healthCheck = {
        command     = ["CMD", "chroma", "--version"]
        interval    = 30
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }
    }
  ])
}

resource "aws_ecs_service" "chroma" {
  name            = "supportsense-chroma"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.chroma.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  # Two tasks must never write to the same index files.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  network_configuration {
    subnets          = aws_subnet.private[*].id
    security_groups  = [aws_security_group.chroma.id]
    assign_public_ip = false
  }

  service_registries {
    registry_arn = aws_service_discovery_service.chroma.arn
  }

  depends_on = [aws_efs_mount_target.chroma]
}
