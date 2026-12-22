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

variable "origins" {
  type        = map(string)
  description = "Public host => origin host, both lowercase."

  validation {
    # The Worker sets this as the URL's host. A value with a scheme, port or path would be dropped or cut silently.
    condition     = alltrue([for host in concat(keys(var.origins), values(var.origins)) : can(regex("^([a-z0-9-]+\\.)+[a-z][a-z0-9-]*$", host))])
    error_message = "Each host and origin must be a plain lowercase hostname."
  }
}

variable "routes" {
  type        = map(string)
  description = "Routes managed here: pattern => Worker that answers it. To back out a move, set the old Worker's name again. No plan deletes a route while this module's call stays in place; removing or renaming the call does. To drop a pattern, delete its route in Cloudflare, then remove it here before the next apply."
}

variable "other_routes" {
  type        = map(string)
  description = "Every other route in the zone: pattern => owning Worker, or \"\" for a route that disables Workers. Compared, never changed."
}

resource "cloudflare_workers_script" "this" {
  account_id         = var.account_id
  script_name        = var.name
  main_module        = "worker.js"
  content_file       = "${path.module}/worker.js"
  content_sha256     = filesha256("${path.module}/worker.js")
  compatibility_date = "2026-06-01"
  bindings           = [{ name = "ORIGINS", type = "json", json = jsonencode(var.origins) }]
}

# No workers.dev address: the Worker answers only on its routes.
resource "cloudflare_workers_script_subdomain" "this" {
  account_id       = var.account_id
  script_name      = cloudflare_workers_script.this.script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_route" "this" {
  for_each = var.routes
  zone_id  = var.zone_id
  pattern  = each.key
  script   = each.value

  depends_on = [cloudflare_workers_script.this]

  lifecycle {
    # Without its route, a host's paths fall to whatever else serves the host.
    prevent_destroy = true
    precondition {
      # A scheme or a wildcard in the host is refused, because that host cannot be looked up in origins.
      condition     = each.value != var.name || contains(keys(var.origins), split("/", each.key)[0])
      error_message = "Route ${each.key} does not start with a host in origins, so the Worker would answer it with 404."
    }
  }
}

# A more specific route wins in Cloudflare, so a route nobody declared can take traffic unseen.
# A managed route's Worker is not compared here: its own resource shows that as a change.
data "cloudflare_workers_routes" "live" {
  zone_id = var.zone_id

  lifecycle {
    postcondition {
      condition = (
        jsonencode({ for r in self.result : r.pattern => r.script == null ? "" : r.script if !contains(keys(var.routes), r.pattern) })
        == jsonencode(var.other_routes)
      )
      error_message = "The zone's unmanaged routes are not exactly other_routes, each with its declared Worker."
    }
  }
}

# Asks through the public address, because a listed route can still be served by something else.
data "http" "probe" {
  for_each           = { for pattern, route in cloudflare_workers_route.this : pattern => route if var.routes[pattern] == var.name }
  url                = "https://${trimsuffix(each.value.pattern, "*")}"
  request_headers    = { X-Edge-Probe = "1" }
  request_timeout_ms = 10000

  retry {
    attempts     = 3
    min_delay_ms = 1000
  }

  lifecycle {
    postcondition {
      condition     = self.status_code == 204 && lookup(self.response_headers, "X-Edge-Probe", "") == "ok"
      error_message = "The Worker did not answer on ${each.key}. A route that moved seconds ago can still be spreading: plan again."
    }
  }
}
