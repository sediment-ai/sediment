# SPDX-License-Identifier: AGPL-3.0-or-later
terraform {
  required_version = ">= 1.9"
}
variable "profile" {
  default = "smoke"
}
variable "scratch" {
  default = 32
  validation {
    condition     = contains([32, 128, 512], var.scratch)
    error_message = "Unpriced storage."
  }
}
locals {
  template = jsondecode(file("${path.module}/workload.json"))
}
output "plan" {
  value = {
    region    = "eu-west-2"
    sizes     = local.template.Mappings.Sizes[var.profile]
    scratch   = var.scratch
    resources = local.template.Resources
    digest    = filesha256("${path.module}/workload.json")
  }
  precondition {
    condition     = !local.template.Resources.Database.Properties.PubliclyAccessible && local.template.Resources.Database.DeletionPolicy == "Delete"
    error_message = "Unsafe database lifecycle."
  }
}
