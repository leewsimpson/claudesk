// png_write.cpp -- see png_write.h for the format notes.

#include "png_write.h"

#include <stdio.h>
#include <vector>

namespace {

uint32_t g_crc32Table[256];
bool g_crc32TableReady = false;

void initCrc32Table() {
  for (uint32_t n = 0; n < 256; n++) {
    uint32_t c = n;
    for (int k = 0; k < 8; k++) {
      c = (c & 1) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
    }
    g_crc32Table[n] = c;
  }
  g_crc32TableReady = true;
}

uint32_t crc32(const uint8_t *data, size_t len) {
  if (!g_crc32TableReady) initCrc32Table();
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; i++) {
    crc = g_crc32Table[(crc ^ data[i]) & 0xFF] ^ (crc >> 8);
  }
  return crc ^ 0xFFFFFFFFu;
}

uint32_t adler32(const uint8_t *data, size_t len) {
  const uint32_t MOD_ADLER = 65521;
  uint32_t a = 1, b = 0;
  for (size_t i = 0; i < len; i++) {
    a = (a + data[i]) % MOD_ADLER;
    b = (b + a) % MOD_ADLER;
  }
  return (b << 16) | a;
}

void putU32BE(std::vector<uint8_t> &out, uint32_t v) {
  out.push_back((uint8_t)(v >> 24));
  out.push_back((uint8_t)(v >> 16));
  out.push_back((uint8_t)(v >> 8));
  out.push_back((uint8_t)(v));
}

void putU16LE(std::vector<uint8_t> &out, uint16_t v) {
  out.push_back((uint8_t)(v & 0xFF));
  out.push_back((uint8_t)(v >> 8));
}

// length(u32 BE) | type(4 bytes) | data | CRC32(u32 BE), CRC covers type+data.
void writeChunk(std::vector<uint8_t> &out, const char type[4], const uint8_t *data, size_t len) {
  putU32BE(out, (uint32_t)len);
  size_t typeStart = out.size();
  out.insert(out.end(), type, type + 4);
  if (len) out.insert(out.end(), data, data + len);
  putU32BE(out, crc32(&out[typeStart], 4 + len));
}

} // namespace

bool writePng565(const char *path, const uint16_t *rgb565, int w, int h) {
  if (!path || !rgb565 || w <= 0 || h <= 0) return false;

  // --- Raw scanline data: one filter byte (0 = none) + w*3 RGB bytes/row ---
  std::vector<uint8_t> raw;
  raw.reserve((size_t)h * (1 + (size_t)w * 3));
  for (int y = 0; y < h; y++) {
    raw.push_back(0x00);
    const uint16_t *row = rgb565 + (size_t)y * w;
    for (int x = 0; x < w; x++) {
      uint16_t c = row[x];
      uint8_t r5 = (c >> 11) & 0x1F;
      uint8_t g6 = (c >> 5) & 0x3F;
      uint8_t b5 = c & 0x1F;
      raw.push_back((uint8_t)((r5 * 255 + 15) / 31));
      raw.push_back((uint8_t)((g6 * 255 + 31) / 63));
      raw.push_back((uint8_t)((b5 * 255 + 15) / 31));
    }
  }

  // --- zlib stream over `raw`: header + stored deflate blocks + adler32 ---
  std::vector<uint8_t> zlib;
  zlib.reserve(raw.size() + raw.size() / 65535 * 5 + 6);
  zlib.push_back(0x78);
  zlib.push_back(0x01);

  const size_t maxBlock = 65535;
  size_t offset = 0;
  do {
    size_t remain = raw.size() - offset;
    size_t blockLen = remain < maxBlock ? remain : maxBlock;
    bool isLast = (offset + blockLen) >= raw.size();
    zlib.push_back(isLast ? 0x01 : 0x00); // BFINAL in bit0, BTYPE=00 (stored)
    putU16LE(zlib, (uint16_t)blockLen);
    putU16LE(zlib, (uint16_t)(~blockLen & 0xFFFF));
    if (blockLen) zlib.insert(zlib.end(), raw.begin() + offset, raw.begin() + offset + blockLen);
    offset += blockLen;
  } while (offset < raw.size());

  putU32BE(zlib, adler32(raw.data(), raw.size()));

  // --- Assemble the PNG file ---
  std::vector<uint8_t> out;
  out.reserve(zlib.size() + 64);
  static const uint8_t sig[8] = {0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A};
  out.insert(out.end(), sig, sig + 8);

  uint8_t ihdr[13];
  uint32_t uw = (uint32_t)w, uh = (uint32_t)h;
  ihdr[0] = (uint8_t)(uw >> 24); ihdr[1] = (uint8_t)(uw >> 16);
  ihdr[2] = (uint8_t)(uw >> 8);  ihdr[3] = (uint8_t)(uw);
  ihdr[4] = (uint8_t)(uh >> 24); ihdr[5] = (uint8_t)(uh >> 16);
  ihdr[6] = (uint8_t)(uh >> 8);  ihdr[7] = (uint8_t)(uh);
  ihdr[8] = 8;  // bit depth
  ihdr[9] = 2;  // colour type: truecolour (RGB)
  ihdr[10] = 0; // compression method
  ihdr[11] = 0; // filter method
  ihdr[12] = 0; // interlace method
  writeChunk(out, "IHDR", ihdr, sizeof(ihdr));
  writeChunk(out, "IDAT", zlib.data(), zlib.size());
  writeChunk(out, "IEND", nullptr, 0);

  FILE *f = fopen(path, "wb");
  if (!f) return false;
  size_t written = fwrite(out.data(), 1, out.size(), f);
  fclose(f);
  return written == out.size();
}
