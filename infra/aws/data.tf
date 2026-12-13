# ------------------------------------------------------------------------------
# RDS Postgres ledger with an RDS-managed master password in Secrets Manager
# ------------------------------------------------------------------------------

resource "aws_db_subnet_group" "ledger" {
  name       = "${local.name_prefix}-ledger"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_kms_key" "ledger" {
  description             = "Encrypts the spend ledger database and application secrets."
  deletion_window_in_days = 14
  enable_key_rotation     = true
}

resource "aws_db_instance" "ledger" {
  identifier                          = "${local.name_prefix}-ledger"
  engine                              = "postgres"
  engine_version                      = "16"
  instance_class                      = var.db_instance_class
  allocated_storage                   = var.db_allocated_storage
  storage_encrypted                   = true
  kms_key_id                          = aws_kms_key.ledger.arn
  db_name                             = "spend_guard"
  username                            = "spend_guard"
  manage_master_user_password         = true
  master_user_secret_kms_key_id       = aws_kms_key.ledger.arn
  db_subnet_group_name                = aws_db_subnet_group.ledger.name
  vpc_security_group_ids              = [aws_security_group.rds.id]
  publicly_accessible                 = false
  multi_az                            = var.environment == "prod"
  backup_retention_period             = 7
  deletion_protection                 = var.environment == "prod"
  skip_final_snapshot                 = var.environment != "prod"
  final_snapshot_identifier           = "${local.name_prefix}-ledger-final"
  iam_database_authentication_enabled = true
  performance_insights_enabled        = true
  performance_insights_kms_key_id     = aws_kms_key.ledger.arn
}

# Application secrets. Values are set out of band (console, CLI, or pipeline),
# never in Terraform state.
resource "aws_secretsmanager_secret" "upstream_api_key" {
  name        = "${local.name_prefix}/upstream-api-key"
  description = "API key for the OpenAI-compatible upstream provider."
  kms_key_id  = aws_kms_key.ledger.arn
}

resource "aws_secretsmanager_secret" "admin_token" {
  name        = "${local.name_prefix}/admin-token"
  description = "Token for the spend guard admin API (overrides, budget status)."
  kms_key_id  = aws_kms_key.ledger.arn
}

resource "aws_secretsmanager_secret" "database_url" {
  name        = "${local.name_prefix}/database-url"
  description = "SQLAlchemy URL for the ledger, assembled from the RDS-managed credentials."
  kms_key_id  = aws_kms_key.ledger.arn
}
