output "alb_dns_name" {
  description = "Internal DNS name of the proxy load balancer."
  value       = aws_lb.proxy.dns_name
}

output "ledger_endpoint" {
  description = "RDS endpoint for the spend ledger."
  value       = aws_db_instance.ledger.address
}

output "ledger_master_secret_arn" {
  description = "Secrets Manager ARN of the RDS-managed master credentials."
  value       = aws_db_instance.ledger.master_user_secret[0].secret_arn
}

output "secret_arns" {
  description = "Application secrets to populate out of band."
  value = {
    upstream_api_key = aws_secretsmanager_secret.upstream_api_key.arn
    admin_token      = aws_secretsmanager_secret.admin_token.arn
    database_url     = aws_secretsmanager_secret.database_url.arn
  }
}
