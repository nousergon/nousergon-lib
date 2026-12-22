terraform {
  required_version = ">= 1.9"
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

variable "account_id" {
  type        = string
  description = "Cloudflare account that holds the Worker."
}

variable "zone_id" {
  type        = string
  description = "Zone that holds the routes."
}

variable "name" {
  type        = string
  description = "Name of the Worker."
}

variable "proxies" {
  type = map(object({
    path   = string
    origin = string
    worker = optional(string)
  }))
  description = "Public host => the path pattern to proxy, such as /app*, and its origin host. worker names another Worker that answers the route instead, to back out a move. No plan deletes a route while this module's call stays in place; removing or renaming the call does. To drop a host, delete its route in Cloudflare, then remove it here before the next apply."

  validation {
    # DNS allows 63 characters a label and 253 in all. A scheme, port, path or IP address does not match.
    condition = alltrue([
      for host in concat(keys(var.proxies), [for proxy in values(var.proxies) : proxy.origin]) :
      length(host) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$", host))
    ])
    error_message = "Each host and origin must be a plain lowercase hostname."
  }
  validation {
    condition     = length(setintersection(keys(var.proxies), [for proxy in values(var.proxies) : proxy.origin])) == 0
    error_message = "An origin is also a proxied host, so the Worker would call itself."
  }
  validation {
    condition     = alltrue([for proxy in values(var.proxies) : can(regex("^/[a-zA-Z0-9/_.~-]*\\*?$", proxy.path)) && proxy.worker != ""])
    error_message = "Each path must start with / and may hold * only at the end. worker may be left out, but not empty."
  }
}

variable "other_routes" {
  type        = map(string)
  description = "Every other route in the zone: pattern => owning Worker, or \"\" for a route that disables Workers. Compared, never changed."

  validation {
    # One pattern a host leaves no question which route wins. Schemes and case are ignored, and a leading * matches any host it could.
    condition = alltrue([
      for pattern in keys(var.other_routes) : alltrue([
        for host in keys(var.proxies) : !(
          startswith(replace(lower(pattern), "/^https?:\\/\\//", ""), "*")
          ? endswith(host, trimprefix(split("/", replace(lower(pattern), "/^https?:\\/\\//", ""))[0], "*"))
          : split("/", replace(lower(pattern), "/^https?:\\/\\//", ""))[0] == host
        )
      ])
    ])
    error_message = "Another route covers a proxied host. A proxied host may have only its one route."
  }
}

locals {
  routes = {
    for host, proxy in var.proxies : host => { pattern = "${host}${proxy.path}", script = coalesce(proxy.worker, var.name) }
  }
  probe_header = "X-Edge-Probe"
}

resource "cloudflare_workers_script" "this" {
  account_id         = var.account_id
  script_name        = var.name
  main_module        = "worker.js"
  content_file       = "${path.module}/worker.js"
  content_sha256     = filesha256("${path.module}/worker.js")
  compatibility_date = "2026-06-01"
  bindings = [
    { name = "NAME", type = "plain_text", text = var.name },
    { name = "ORIGINS", type = "json", json = jsonencode({ for host, proxy in var.proxies : host => proxy.origin }) },
    { name = "PROBE_HEADER", type = "plain_text", text = local.probe_header },
  ]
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
          for route in self.result : "${route.pattern} ${route.script == null ? "" : route.script}"
          if !contains([for managed in values(local.routes) : managed.pattern], route.pattern)
        ]))
        == jsonencode(sort([for pattern, script in var.other_routes : "${pattern} ${script}"]))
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
        jsonencode(sort([for route in self.result : "${route.pattern} ${route.script == null ? "" : route.script}"]))
        == jsonencode(sort(concat(
          [for managed in values(local.routes) : "${managed.pattern} ${managed.script}"],
          [for pattern, script in var.other_routes : "${pattern} ${script}"],
        )))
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
      condition     = (lookup(self.response_headers, local.probe_header, "") == "${var.name} ${each.value}")
      error_message = "This Worker did not answer at this route's address. A route that moved seconds ago can still be spreading: plan again."
    }
  }
}
