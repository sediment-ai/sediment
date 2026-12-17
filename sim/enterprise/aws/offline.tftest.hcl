run "private" {
  command = plan
  assert {
    condition     = output.plan.sizes.DB == "db.m7g.large" && !output.plan.resources.Primary.Properties.MapPublicIpOnLaunch
    error_message = "Unsafe smoke."
  }
}
run "larger" {
  command = plan
  variables {
    profile = "campaign"
    scratch = 512
  }
  assert {
    condition     = output.plan.sizes.API == "m7i.2xlarge" && output.plan.scratch == 512
    error_message = "Wrong profile."
  }
}
