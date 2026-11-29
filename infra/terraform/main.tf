resource "yandex_vpc_network" "bot_net" {
  name = "tgbot"
}


resource "yandex_vpc_subnet" "bot_subnet" {
  v4_cidr_blocks = ["10.2.0.0/24"]
  zone           = "ru-central1-a"
  network_id     = yandex_vpc_network.bot_net.id
  name           = "tgbot-subnet"
}


data "yandex_compute_image" "ubuntu" {
  family = "ubuntu-2204-lts"
}


resource "yandex_compute_instance" "default" {
  name        = "tgbot-vm"
  platform_id = "standard-v3"
  zone        = "ru-central1-a"

  resources {
    cores         = 2
    memory        = 4
    core_fraction = 50
  }

  boot_disk {
    initialize_params {
      image_id = data.yandex_compute_image.ubuntu.id
      size     = 30
      type     = "network-hdd"
    }
  }

  network_interface {
    subnet_id          = yandex_vpc_subnet.bot_subnet.id
    nat                = true
    security_group_ids = [yandex_vpc_security_group.bot_sg.id]
  }

  metadata = {
    ssh-keys = "ubuntu:${file(pathexpand("~/.ssh/id_ed25519_friend.pub"))}"
  }
}


resource "yandex_vpc_security_group" "bot_sg" {
  name        = "tgbot-security"
  description = "Security group for AI Knowledge Bot"
  network_id  = yandex_vpc_network.bot_net.id

  ingress {
    protocol       = "TCP"
    description    = "ssh"
    v4_cidr_blocks = ["84.200.73.88/32"]
    port           = 22
  }

  egress {
    protocol       = "ANY"
    description    = "Allow outbound connections"
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}
