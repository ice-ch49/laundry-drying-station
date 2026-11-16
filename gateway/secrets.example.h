// secrets.example.h — template for gateway/secrets.h
// 1. Copy this file and rename the copy to secrets.h (same folder)
// 2. Fill in the real values in secrets.h
// secrets.h is in .gitignore: never commit it. Only this example file goes to GitHub.
#pragma once

// ---- Wi-Fi ----
#define WIFI_SSID      "your-wifi-name"
#define WIFI_PASSWORD  "your-wifi-password"

// ---- Cloud API ----
#define API_BASE_URL   "https://your-backend.example.com"
#define DEVICE_TOKEN   "replace-with-device-token"   // must match DEVICE_TOKEN in cloud/.env

// ---- TLS (E5): root CA of the cloud server, used to verify its certificate ----
static const char *ROOT_CA_CERT = R"EOF(
-----BEGIN CERTIFICATE-----
paste the server's root CA certificate here
-----END CERTIFICATE-----
)EOF";

// ---- OTA update (E6): password the gateway requires before accepting new firmware ----
#define OTA_PASSWORD   "replace-with-ota-password"
