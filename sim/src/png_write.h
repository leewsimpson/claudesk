// png_write.h -- tiny, dependency-free 8-bit RGB PNG encoder.
//
// No zlib: the IDAT payload is a zlib stream built entirely from *stored*
// (uncompressed) deflate blocks. Files come out a few hundred KB for a
// 466x466 frame -- fine for throwaway simulator screenshots/captures.
#pragma once

#include <stdint.h>

// Writes an 8-bit RGB PNG. `rgb565` is w*h pixels, row-major.
// Returns true on success.
bool writePng565(const char *path, const uint16_t *rgb565, int w, int h);
