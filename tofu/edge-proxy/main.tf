terraform {
  required_version = ">= 1.11"
  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.30.0"
    }
    http = {
      source  = "hashicorp/http"
      version = "3.6.3"
    }
  }
}

# Rules sit in the validations, not the types: a typed object drops an unknown member silently, and a type error prints the entry.
# The maps are marked sensitive only so that a refused one is not printed. The locals below lift that for accepted values.
variable "account_id" {
  type        = string
  description = "Cloudflare account that holds the Worker."
  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.account_id))
    error_message = "A Cloudflare account id is 32 hexadecimal characters."
  }
}

variable "zone_id" {
  type        = string
  description = "Zone that holds the routes."
  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.zone_id))
    error_message = "A Cloudflare zone id is 32 hexadecimal characters."
  }
}

variable "name" {
  type        = string
  description = "Name of the Worker."
  validation {
    condition     = can(regex("^[a-z0-9_-]{1,63}$", var.name))
    error_message = "A Worker's name has 1 to 63 lowercase letters, digits, - or _."
  }
}

variable "proxies" {
  type        = any
  sensitive   = true
  description = <<-EOT
    Public host => { path, origin, worker }. path is the pattern to proxy, such as /app*; without the * it misses addresses with a query string.
    origin is the host that answers. worker is optional: another Worker that answers the route instead, to back out a move.
    No plan deletes a route while this module's call stays in place; removing or renaming the call does.
    To drop a host, or change its path, do it in Cloudflare first, then here before the next apply.
  EOT

  validation {
    # DNS allows 63 characters a label and 253 in all. A scheme, port, path or IP address does not match.
    condition = try(alltrue([
      for host in concat(keys(var.proxies), [for proxy in values(var.proxies) : proxy.origin]) :
      length(host) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", host))
    ]), false)
    error_message = "Each host and origin must be a plain lowercase hostname."
  }
  validation {
    condition     = try(length(setintersection(keys(var.proxies), [for proxy in values(var.proxies) : proxy.origin])) == 0, false)
    error_message = "An origin is also a proxied host, so the Worker would call itself."
  }
  validation {
    condition = try(alltrue([
      for proxy in values(var.proxies) : length(setsubtract(keys(proxy), ["path", "origin", "worker"])) == 0
      && can(regex("^/[a-zA-Z0-9/_.~-]*\\*?$", proxy.path)) && can(regex("^[a-z0-9_-]{1,63}$", try(proxy.worker, "none")))
    ]), false)
    error_message = "Each entry holds path, origin and optionally worker. A path starts with / and may hold * only at the end."
  }
}

variable "other_routes" {
  type        = any
  sensitive   = true
  description = "Every other route in the zone: pattern => owning Worker, or \"\" for a route that disables Workers. Compared, never changed."

  validation {
    condition = try(alltrue([
      for pattern, script in var.other_routes :
      can(regex("^(https?://)?(\\*|\\*?[a-z0-9.-]*[a-z0-9])(/[^*]*\\*?)?$", lower(pattern))) && can(regex("^[a-z0-9_-]{0,63}$", script))
    ]), false)
    error_message = "Each pattern is a host, which may start with *, and a path, which may end with *. Each value is a Worker's name or \"\"."
  }
  validation {
    # One pattern a host leaves no question which route wins. Schemes and case are ignored, and a leading * matches any host it could.
    condition = try(alltrue([
      for pattern_host in [for pattern in keys(var.other_routes) : split("/", replace(lower(pattern), "/^https?:\\/\\//", ""))[0]] : alltrue([
        for host in keys(var.proxies) : !(startswith(pattern_host, "*") ? endswith(host, trimprefix(pattern_host, "*")) : pattern_host == host)
      ])
    ]), false)
    error_message = "Another route covers a proxied host. A proxied host may have only its one route."
  }
}

locals {
  routes = tomap({
    for host, proxy in nonsensitive(var.proxies) : host => { pattern = "${host}${proxy.path}", script = try(proxy.worker, var.name) }
  })
  managed_patterns = [for route in values(local.routes) : route.pattern]
  managed_rows     = [for route in values(local.routes) : jsonencode([route.pattern, route.script])]
  other_rows       = [for pattern, script in nonsensitive(var.other_routes) : jsonencode([pattern, script])]

  # The Worker answers a request that has this header with the header set to this prefix and the address it saw.
  probe_header = "X-Edge-Probe"
  probe_prefix = "${var.name} "
}

resource "cloudflare_workers_script" "this" {
  account_id         = var.account_id
  script_name        = var.name
  main_module        = "worker.js"
  content_file       = "${path.module}/worker.js"
  content_sha256     = filesha256("${path.module}/worker.js")
  compatibility_date = "2026-06-01"
  bindings = [
    { name = "ORIGINS", type = "json", json = jsonencode({ for host, proxy in nonsensitive(var.proxies) : host => proxy.origin }) },
    { name = "PROBE_HEADER", type = "plain_text", text = local.probe_header },
    { name = "PROBE_PREFIX", type = "plain_text", text = local.probe_prefix },
  ]

  lifecycle {
    # After a rename, routes move to the new Worker before the old one goes.
    create_before_destroy = true
  }
}

# No workers.dev address: the Worker answers only on its routes.
resource "cloudflare_workers_script_subdomain" "this" {
  account_id       = var.account_id
  script_name      = cloudflare_workers_script.this.script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_route" "this" {
  for_each   = local.routes
  zone_id    = var.zone_id
  pattern    = each.value.pattern
  script     = each.value.script
  depends_on = [cloudflare_workers_script.this]

  lifecycle {
    # Without its route, a host's paths fall to whatever else serves the host.
    prevent_destroy = true
  }
}

# Read before any change, so a route nobody declared stops the plan: a more specific route takes traffic unseen.
data "cloudflare_workers_routes" "before" {
  zone_id = var.zone_id

  lifecycle {
    postcondition {
      condition = (
        jsonencode(sort([
          for route in self.result : jsonencode([route.pattern, route.script == null ? "" : route.script])
          if !contains(local.managed_patterns, route.pattern)
        ])) == jsonencode(sort(local.other_rows))
      )
      error_message = "The zone's unmanaged routes are not exactly other_routes, each with its declared Worker."
    }
  }
}

# Read after a pending route change, or during the plan when there is none: the zone holds exactly what is declared.
data "cloudflare_workers_routes" "after" {
  zone_id    = var.zone_id
  depends_on = [cloudflare_workers_route.this]

  lifecycle {
    postcondition {
      condition = (
        jsonencode(sort([for route in self.result : jsonencode([route.pattern, route.script == null ? "" : route.script])]))
        == jsonencode(sort(concat(local.managed_rows, local.other_rows)))
      )
      error_message = "The zone's routes are not exactly proxies and other_routes, each with its declared Worker."
    }
  }
}

# Asks through the public address, because a listed route can still be served by something else, such as a redirect rule.
# Only routes given to this Worker are probed. A route handed to another Worker is only compared above.
data "http" "probe" {
  for_each           = { for host, route in local.routes : host => trimsuffix(route.pattern, "*") if route.script == var.name }
  url                = "https://${each.value}"
  request_headers    = { (local.probe_header) = "1" }
  request_timeout_ms = 10000
  depends_on         = [cloudflare_workers_route.this]

  retry {
    attempts     = 3
    min_delay_ms = 1000
  }

  lifecycle {
    postcondition {
      # The Worker answers with its own name and the address it saw, so an answer reached through a redirect does not count.
      condition     = (lookup(self.response_headers, local.probe_header, "") == "${local.probe_prefix}${each.value}")
      error_message = "This Worker did not answer at this route's address. A route that moved seconds ago can still be spreading: plan again."
    }
  }
}
