# Each run is named for the production failure it prevents. The first applies; the rest plan against that state, as a nightly run does.
variables {
  account_id   = "0123456789abcdef0123456789abcdef"
  zone_id      = "0123456789abcdef0123456789abcdea"
  name         = "edge"
  proxies      = { "app.example.com" = { path = "/dash*", origin = "app-origin.example.com" } }
  other_routes = { "live.example.com/*" = "other" }
}

mock_provider "cloudflare" {
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "undeclared"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
      { id = "3", pattern = "https://app.example.com/dash/health", script = null },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "managed_missing"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [{ id = "2", pattern = "live.example.com/*", script = "other" }] }
  }
}

mock_provider "http" {
  mock_data "http" {
    defaults = { response_headers = { "X-Edge-Probe" = "edge@https://app.example.com/dash" } }
  }
}

mock_provider "http" {
  alias = "redirected"
  mock_data "http" {
    defaults = { response_headers = { "X-Edge-Probe" = "edge@https://app.example.com/dash?variant=1" } }
  }
}

run "a_correct_zone_is_refused" {}

run "a_managed_route_missing_from_the_zone_looks_clean" {
  command = plan
  providers = {
    cloudflare = cloudflare.managed_missing
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.after]
}

run "a_redirect_answers_for_the_route" {
  command = plan
  providers = {
    cloudflare = cloudflare
    http       = http.redirected
  }
  expect_failures = [data.http.probe]
}

run "an_undeclared_route_takes_traffic_while_a_change_waits" {
  command = plan
  variables {
    proxies = {
      "app.example.com" = { path = "/dash*", origin = "app-origin.example.com" }
      "new.example.com" = { path = "/*", origin = "new-origin.example.com" }
    }
  }
  providers = {
    cloudflare = cloudflare.undeclared
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.before]
}

run "a_handed_back_route_is_deleted_or_probed" {
  command = plan
  variables {
    proxies = { "app.example.com" = { path = "/dash*", origin = "app-origin.example.com", worker = "old" } }
  }
  assert {
    condition     = cloudflare_workers_route.this["app.example.com"].script == "old" && length(data.http.probe) == 0
    error_message = "A route handed back must stay, answer from its old Worker and not be probed."
  }
}

run "another_route_wins_on_a_proxied_host" {
  command = plan
  variables {
    other_routes = { "live.example.com/*" = "other", "https://App.example.com/dash/*" = "other" }
  }
  expect_failures = [var.other_routes]
}

run "a_wildcard_host_wins_on_a_proxied_host" {
  command = plan
  variables {
    other_routes = { "live.example.com/*" = "other", "*example.com/dash/x" = "other" }
  }
  expect_failures = [var.other_routes]
}

run "an_origin_dns_cannot_hold" {
  command = plan
  variables {
    proxies = { "app.example.com" = { path = "/dash*", origin = "a123456789012345678901234567890123456789012345678901234567890123.example.com" } }
  }
  expect_failures = [var.proxies]
}

run "a_worker_calls_itself" {
  command = plan
  variables {
    proxies = { "app.example.com" = { path = "/dash*", origin = "app.example.com" } }
  }
  expect_failures = [var.proxies]
}

run "a_misspelt_member_is_dropped_silently" {
  command = plan
  variables {
    proxies = { "app.example.com" = { path = "/dash*", origin = "app-origin.example.com", workr = "old" } }
  }
  expect_failures = [var.proxies]
}

run "a_mistyped_worker_is_given_the_route" {
  command = plan
  variables {
    proxies = { "app.example.com" = { path = "/dash*", origin = "app-origin.example.com", worker = true } }
  }
  expect_failures = [var.proxies]
}
