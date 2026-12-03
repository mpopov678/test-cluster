variable "proxmox_api_token" {
  description = "Proxmox API token, format USER@REALM!TOKENID=SECRET (e.g. terraform@pve!tofu=...)"
  type        = string
  sensitive   = true
}

variable "root_password" {
  description = "Root password of the Hermes container"
  type        = string
  sensitive   = true
}
