resource "aws_db_instance" "orders" {
  engine = "postgres"
}

resource "aws_s3_bucket" "uploads" {
  bucket = "uploads"
}

resource "aws_iam_role" "ignored" {
  name = "ignored"
}
