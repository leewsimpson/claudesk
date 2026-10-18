// Notification-beep audio -- ES8311 codec (I2S) driving the board's
// speaker. Real hardware only (ESP32_ARCH_ESP32); the sim never compiles
// this file at all (sim/build.sh lists its sources explicitly and this
// isn't one of them -- see CLAUDE.md), so there is no sim-side guard to
// maintain here. main.cpp's include of audio.h is itself guarded with
// `#if defined(ARDUINO_ARCH_ESP32)`.
//
// Playback runs on its own FreeRTOS task (audioTaskEntry below), fed by a
// small queue -- audioRequestBeep() only ever does an O(1) xQueueSend, so
// loop() never blocks on I2S/DMA the way a direct i2s.write() call would
// (CLAUDE.md "Loop timing / watchdog").

#include "audio.h"

#include <Arduino.h>
#include <math.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "ESP_I2S.h"
#include "pin_config.h"
#include "es8311.h"

namespace {

constexpr int AUDIO_SAMPLE_RATE = 16000;
constexpr int AUDIO_CHUNK_FRAMES = 256; // per-channel frames per i2s.write() call -- keeps the tone
                                         // synthesis buffer small (1KB) instead of allocating the
                                         // whole ~90ms clip at once (task brief: no PCM blob)
constexpr int AUDIO_VOICE_VOLUME = 70;  // 0-100 -- a notification beep, not media playback, so below
                                         // the ES8311 example's 90
constexpr float AUDIO_FADE_MS = 5.0f;   // linear fade in/out per tone, avoids a click at start/stop

I2SClass i2s;
QueueHandle_t g_beepQueue = nullptr;
bool g_audioReady = false; // both I2S and the ES8311 codec initialized successfully

esp_err_t es8311CodecInit() {
  es8311_handle_t handle = es8311_create(0, ES8311_ADDRESS_0);
  if (!handle) return ESP_FAIL;

  const es8311_clock_config_t clk = {
      .mclk_inverted = false,
      .sclk_inverted = false,
      .mclk_from_mclk_pin = true,
      .mclk_frequency = AUDIO_SAMPLE_RATE * 256,
      .sample_frequency = AUDIO_SAMPLE_RATE,
  };

  esp_err_t err = es8311_init(handle, &clk, ES8311_RESOLUTION_16, ES8311_RESOLUTION_16);
  if (err != ESP_OK) return err;
  err = es8311_sample_frequency_config(handle, clk.mclk_frequency, clk.sample_frequency);
  if (err != ESP_OK) return err;
  err = es8311_microphone_config(handle, false); // no mic use here, but the init sequence expects a call
  if (err != ESP_OK) return err;
  return es8311_voice_volume_set(handle, AUDIO_VOICE_VOLUME, nullptr);
}

// Synthesizes and plays one sine-wave tone, in AUDIO_CHUNK_FRAMES-sized
// interleaved-stereo chunks (mono content, duplicated to both channels).
// Blocks inside i2s.write() until the DMA queue accepts each chunk -- fine
// here, this only ever runs on audioTaskEntry's own stack/task, never on
// the render loop.
void playTone(float freqHz, uint32_t durationMs) {
  static int16_t chunk[AUDIO_CHUNK_FRAMES * 2];

  const uint32_t totalFrames = AUDIO_SAMPLE_RATE * durationMs / 1000;
  const uint32_t fadeFrames = (uint32_t)(AUDIO_SAMPLE_RATE * AUDIO_FADE_MS / 1000.0f);
  const float phaseInc = 2.0f * (float)M_PI * freqHz / (float)AUDIO_SAMPLE_RATE;

  float phase = 0.0f;
  uint32_t framesDone = 0;
  while (framesDone < totalFrames) {
    uint32_t n = totalFrames - framesDone;
    if (n > AUDIO_CHUNK_FRAMES) n = AUDIO_CHUNK_FRAMES;

    for (uint32_t i = 0; i < n; i++) {
      uint32_t g = framesDone + i;
      float env = 1.0f;
      if (g < fadeFrames) env = (float)g / (float)fadeFrames;
      else if (g >= totalFrames - fadeFrames) env = (float)(totalFrames - g) / (float)fadeFrames;

      int16_t s = (int16_t)(env * 0.6f * 32767.0f * sinf(phase));
      chunk[i * 2] = s;
      chunk[i * 2 + 1] = s;

      phase += phaseInc;
      if (phase > 2.0f * (float)M_PI) phase -= 2.0f * (float)M_PI;
    }

    i2s.write((uint8_t *)chunk, n * 2 * sizeof(int16_t));
    framesDone += n;
  }
}

// Beep A ("your turn" -- st -> waiting): one short beep.
// Beep B (st -> question): a two-note rise -- audibly different from Beep A
// in both note count and pitch, per the task brief.
void playFinishBeep() { playTone(880.0f, 90); }
void playQuestionBeep() {
  playTone(660.0f, 60);
  playTone(990.0f, 60);
}

void audioTaskEntry(void *) {
  // Pin mapping verified against vendor-repo/examples/arduino/08_ES8311's
  // working call (`i2s.setPins(BCLKPIN, WSPIN, DIPIN, DOPIN, MCLKPIN)`):
  // ESP_I2S's setPins() signature is (bclk, ws, dout, din, mclk), and
  // pin_config.h's DIPIN(8)/DOPIN(10) are named from the *codec's*
  // perspective, not the MCU's -- DIPIN==8 is the pin the other (I2S_*_IO)
  // macro set in pin_config.h calls I2S_DO_IO (the MCU's data-OUT pin), and
  // DOPIN==10 matches I2S_DI_IO. So passing (..., DIPIN, DOPIN, ...) here
  // is correct for (dout, din) despite how it reads -- this is the exact
  // argument order the vendor example drives, not a guess.
  i2s.setPins(BCLKPIN, WSPIN, DIPIN, DOPIN, MCLKPIN);
  bool i2sOk = i2s.begin(I2S_MODE_STD, AUDIO_SAMPLE_RATE, I2S_DATA_BIT_WIDTH_16BIT,
                         I2S_SLOT_MODE_STEREO, I2S_STD_SLOT_BOTH);
  if (!i2sOk) {
    Serial.println("[audio] I2S init failed");
  } else if (es8311CodecInit() != ESP_OK) {
    // Deliberately NOT calling Wire.begin() again here -- setup() already
    // brought the bus up on IIC_SDA/IIC_SCL for the touch controller, and
    // es8311's driver talks to the codec through the ESP-IDF I2C HAL
    // directly (i2cWrite()/i2cWriteReadNonStop() in es8311.c, not the
    // Arduino Wire object), so it rides that existing bus/port as-is. The
    // vendor's own 08_ES8311 example re-calls Wire.begin() with the same
    // pins from its audio task, which is redundant there for the same
    // reason -- not repeating it here per the task brief's caution against
    // fighting the touch controller's init.
    Serial.println("[audio] ES8311 init failed");
  } else {
    g_audioReady = true;
  }

  for (;;) {
    BeepKind kind;
    if (xQueueReceive(g_beepQueue, &kind, portMAX_DELAY) != pdTRUE) continue;
    if (!g_audioReady) continue; // no working DAC -- drop the request silently
    if (kind == BEEP_FINISH) playFinishBeep();
    else playQuestionBeep();
  }
}

} // namespace

void audioInit() {
  pinMode(PA, OUTPUT);
  digitalWrite(PA, HIGH); // speaker amp enable -- silent without this even with I2S+codec both up

  g_beepQueue = xQueueCreate(4, sizeof(BeepKind));
  xTaskCreatePinnedToCore(audioTaskEntry, "audio", 4096, nullptr, 1, nullptr, 1);
}

void audioRequestBeep(BeepKind kind) {
  if (!g_beepQueue) return;
  xQueueSend(g_beepQueue, &kind, 0); // 0-tick timeout -- never blocks loop()
}
