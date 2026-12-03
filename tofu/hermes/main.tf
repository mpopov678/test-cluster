# Hermes Agent LXC on pve2 (OpenTofu, bpg/proxmox).
# Only the container lives here; what runs inside it is configured separately.
# Secrets come from terraform.tfvars (gitignored: this repo is public).

terraform {
  required_version = ">= 1.8"
  required_providers {
    proxmox = {
      source  = "bpg/proxmox"
      version = "~> 0.123"
    }
  }
}

provider "proxmox" {
  endpoint  = "https://192.168.88.6:8006/"
  api_token = var.proxmox_api_token
  # Proxmox self-signed certificate
  insecure = true
}

resource "proxmox_download_file" "debian_13" {
  node_name    = "pve2"
  datastore_id = "local"
  content_type = "vztmpl"
  url          = "http://download.proxmox.com/images/system/debian-13-standard_13.6-1_amd64.tar.zst"
}

resource "proxmox_virtual_environment_container" "hermes" {
  node_name     = "pve2"
  vm_id         = 109
  description   = "Hermes Agent (managed by OpenTofu: testrepo/tofu/hermes)"
  tags          = ["hermes"]
  unprivileged  = true
  start_on_boot = true
  started       = true

  # systemd in Debian 13 needs nesting in an unprivileged container (same as technitium)
  features {
    nesting = true
  }

  operating_system {
    template_file_id = proxmox_download_file.debian_13.id
    type             = "debian"
  }

  cpu {
    cores = 2
  }

  memory {
    dedicated = 3072
    swap      = 512
  }

  disk {
    datastore_id = "local-lvm"
    size         = 20
  }

  network_interface {
    name        = "eth0"
    bridge      = "vmbr0"
    mac_address = "BC:24:11:DD:FE:BB"
    firewall    = false
  }

  initialization {
    hostname = "hermes"

    ip_config {
      ipv4 {
        address = "192.168.88.20/24"
        gateway = "192.168.88.1"
      }
    }

    dns {
      domain  = "lab.mpopov.net"
      servers = ["192.168.88.2"]
    }

    user_account {
      password = var.root_password
      keys     = [trimspace(file(pathexpand("~/.ssh/id_ed25519.pub")))]
    }
  }

  lifecycle {
    # Recreating the container would wipe ~/.hermes (memory, skills, sessions)
    prevent_destroy = true
    # A newer template download must not force a rebuild
    ignore_changes = [operating_system[0].template_file_id]
  }
}

output "hermes_ip" {
  value = "192.168.88.20"
}
