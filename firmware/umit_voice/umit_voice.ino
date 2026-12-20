// Úmit Voice — экспериментальная прошивка XIAO nRF52840 Sense
// Ядро: Seeeduino:nrf52 1.1.13 (non-mbed, Adafruit bootloader + Bluefruit).
//
// Что делает:
//   * пишет клип со встроенного PDM-микрофона в RAM (моно, 16 бит, 16000 Гц);
//   * отдаёт клип по USB-CDC или по BLE (свой сервис, отдельно от DFU);
//   * BLE DFU-сервис (BLEDfu) — штатный вход загрузчика в OTA по команде с ПК;
//   * команды OTA/UF2 по USB или BLE — вход в загрузчик без кнопки;
//   * STREAM/STOP по BLE — непрерывный поток PCM: пакет = [seq u32 LE][120 отсчётов int16];
//   * FREC/FGET — запись в QSPI-флеш капы без связи (во рту) и выгрузка потом теми же пакетами.
//
// Протокол одинаков для USB и BLE, см. docs/PROTOCOL.md.

#include <Adafruit_TinyUSB.h>
#include <bluefruit.h>
#include <Adafruit_SPIFlash.h>

#define FW_VERSION "0.4.1"

// PDM-микрофон ведём своим драйвером на регистрах: в PDM.cpp ядра 1.1.13
// не задаётся первый DMA-буфер, и после одного буфера поток встаёт (проверено 0.1.1).
// Частота: PDMCLKCTRL 1.280 МГц / RATIO 80 = 16000 Гц (тактирование от HFXO).
static const uint32_t SAMPLE_RATE = 16000;
static const uint32_t MAX_SAMPLES = SAMPLE_RATE * 3;      // 3 с
static const uint32_t WARMUP_SAMPLES = SAMPLE_RATE / 10;  // 100 мс: запуск микрофона и фильтра
static const uint32_t CHUNK = 1024;                       // отсчётов на один DMA-блок (64 мс)
static const uint32_t BUF_SAMPLES = ((MAX_SAMPLES + WARMUP_SAMPLES + CHUNK - 1) / CHUNK) * CHUNK;
static uint8_t micGain = 0x28;                            // 0x28 = 0 дБ, шаг 0.5 дБ, 0x00..0x50
static uint8_t micEdge = PDM_MODE_EDGE_LeftFalling;       // фронт, на котором микрофон выдаёт данные

// ---------- BLE ----------
// Базовый UUID сервиса аудио: 4f6d6974-xxxx-4a2b-9c2e-0a1b2c3d4e5f («Omit»)
static const uint8_t UUID_SVC[]  = {0x5f,0x4e,0x3d,0x2c,0x1b,0x0a,0x2e,0x9c,0x2b,0x4a,0x01,0x00,0x74,0x69,0x6d,0x4f};
static const uint8_t UUID_CTRL[] = {0x5f,0x4e,0x3d,0x2c,0x1b,0x0a,0x2e,0x9c,0x2b,0x4a,0x02,0x00,0x74,0x69,0x6d,0x4f};
static const uint8_t UUID_STAT[] = {0x5f,0x4e,0x3d,0x2c,0x1b,0x0a,0x2e,0x9c,0x2b,0x4a,0x03,0x00,0x74,0x69,0x6d,0x4f};
static const uint8_t UUID_DATA[] = {0x5f,0x4e,0x3d,0x2c,0x1b,0x0a,0x2e,0x9c,0x2b,0x4a,0x04,0x00,0x74,0x69,0x6d,0x4f};

BLEDfu bledfu;
BLEDis bledis;
BLEService audioSvc(UUID_SVC);
BLECharacteristic ctrlChr(UUID_CTRL);  // write: текстовая команда
BLECharacteristic statChr(UUID_STAT);  // notify: текстовые строки статуса
BLECharacteristic dataChr(UUID_DATA);  // notify: [seq u16 LE][PCM байты]

// ---------- запись ----------
static int16_t clipBuf[BUF_SAMPLES];
static int16_t *const clip = clipBuf + WARMUP_SAMPLES;  // клип начинается после прогрева
static int16_t pdmScratch[CHUNK];                       // куда DMA пишет после конца клипа
static volatile uint32_t chunksStarted = 0;
static volatile uint32_t chunksNeeded = 0;
static volatile uint32_t tFirstUs = 0, tLastUs = 0;
static volatile bool pdmDone = false;

// ---------- поток по BLE ----------
// Кольцо блоков живёт в clipBuf (клип и поток не работают одновременно).
static const uint32_t S_CHUNK = 120;                     // отсчётов на пакет: 240 Б + 4 Б seq = 244 (MTU 247)
static const uint32_t S_RING = BUF_SAMPLES / S_CHUNK;    // ≈409 × 7.5 мс ≈ 3 с запаса на просадки радио
static const uint32_t S_WARMUP_CHUNKS = 14;              // ~100 мс прогрева не отправляем
static_assert(S_CHUNK * S_RING <= BUF_SAMPLES, "кольцо не помещается в clipBuf");
static volatile bool streaming = false;
static volatile uint32_t sStarted = 0;                   // число событий STARTED
static uint32_t sSent = 0;                               // следующий блок к отправке
static uint32_t sDropped = 0;                            // блоков потеряно из-за переполнения кольца
static uint32_t sLastStatMs = 0;
static bool flashRec = false;                            // кольцо PDM занято записью во флеш (не поток)
static uint32_t sLostLinkMs = 0;                         // когда пропала связь во время потока (0 — связь есть)
static const uint32_t S_ORPHAN_MS = 30000;               // без связи дольше — останавливаем микрофон (батарея)
static uint32_t clipLen = 0;
static uint32_t clipId = 0;
static uint32_t clipCrc = 0;
static uint32_t clipDurUs = 0;
static bool clipReady = false;

enum Src { SRC_USB, SRC_BLE };
static char bleCmd[64];
static volatile bool bleCmdPending = false;
static uint16_t bleConn = BLE_CONN_HANDLE_INVALID;

static uint32_t crc32(const uint8_t *p, size_t n) {
  uint32_t c = 0xFFFFFFFFu;
  while (n--) {
    c ^= *p++;
    for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
  }
  return ~c;
}

static void led(bool r, bool g, bool b) {  // общий анод: LOW = горит
  digitalWrite(LED_RED, r ? LOW : HIGH);
  digitalWrite(LED_GREEN, g ? LOW : HIGH);
  digitalWrite(LED_BLUE, b ? LOW : HIGH);
}

// STARTED = PDM защёлкнул PTR и пишет блок k-1; сразу задаём адрес блока k.
extern "C" void PDM_IRQHandler(void) {
  if (streaming && NRF_PDM->EVENTS_STARTED) {
    NRF_PDM->EVENTS_STARTED = 0;
    uint32_t k = ++sStarted;  // DMA пишет блок k-1, готовы блоки 0..k-2
    NRF_PDM->SAMPLE.PTR = (uint32_t)(clipBuf + (k % S_RING) * S_CHUNK);
    return;
  }
  if (NRF_PDM->EVENTS_STARTED) {
    NRF_PDM->EVENTS_STARTED = 0;
    uint32_t k = ++chunksStarted;
    if (k == 1) tFirstUs = micros();
    if (k < chunksNeeded) {
      NRF_PDM->SAMPLE.PTR = (uint32_t)(clipBuf + k * CHUNK);
    } else {
      NRF_PDM->SAMPLE.PTR = (uint32_t)pdmScratch;
      if (k == chunksNeeded + 1) {  // блок chunksNeeded-1 записан целиком
        tLastUs = micros();
        NRF_PDM->TASKS_STOP = 1;
      }
    }
  }
  if (NRF_PDM->EVENTS_STOPPED) {
    NRF_PDM->EVENTS_STOPPED = 0;
    pdmDone = true;
  }
  if (NRF_PDM->EVENTS_END) NRF_PDM->EVENTS_END = 0;
}

// Отправка строки статуса в оба канала, которые нужны
static void say(Src src, const char *s) {
  if (src == SRC_USB) {
    Serial.println(s);
  } else if (bleConn != BLE_CONN_HANDLE_INVALID) {
    statChr.notify(bleConn, s, strlen(s));
  }
}

static const char *recStage = "idle";

static bool record(uint32_t ms) {
  uint32_t n = (uint64_t)ms * SAMPLE_RATE / 1000;
  recStage = "args";
  if (n == 0 || n > MAX_SAMPLES) return false;
  clipReady = false;
  clipLen = 0;
  led(false, true, false);

  recStage = "hfclk";  // точная частота: кварц HFXO, а не RC-генератор
  sd_clock_hfclk_request();
  uint32_t running = 0, t = millis();
  while (!running && millis() - t < 100) sd_clock_hfclk_is_running(&running);

  pinMode(PIN_PDM_PWR, OUTPUT);
  digitalWrite(PIN_PDM_PWR, HIGH);
  pinMode(PIN_PDM_CLK, OUTPUT);
  digitalWrite(PIN_PDM_CLK, LOW);
  pinMode(PIN_PDM_DIN, INPUT);

  chunksNeeded = (WARMUP_SAMPLES + n + CHUNK - 1) / CHUNK;
  chunksStarted = 0;
  pdmDone = false;
  memset(clipBuf, 0, sizeof clipBuf);  // чтобы недописанное не выглядело как звук

  NRF_PDM->PSEL.CLK = g_ADigitalPinMap[PIN_PDM_CLK];
  NRF_PDM->PSEL.DIN = g_ADigitalPinMap[PIN_PDM_DIN];
  NRF_PDM->PDMCLKCTRL = PDM_PDMCLKCTRL_FREQ_1280K;
  NRF_PDM->RATIO = PDM_RATIO_RATIO_Ratio80 << PDM_RATIO_RATIO_Pos;
  NRF_PDM->MODE = (PDM_MODE_OPERATION_Mono << PDM_MODE_OPERATION_Pos) |
                  ((uint32_t)micEdge << PDM_MODE_EDGE_Pos);
  NRF_PDM->GAINL = micGain;
  NRF_PDM->GAINR = micGain;
  NRF_PDM->SAMPLE.PTR = (uint32_t)clipBuf;
  NRF_PDM->SAMPLE.MAXCNT = CHUNK;
  NRF_PDM->EVENTS_STARTED = 0;
  NRF_PDM->EVENTS_STOPPED = 0;
  NRF_PDM->EVENTS_END = 0;
  NRF_PDM->INTENSET = PDM_INTENSET_STARTED_Msk | PDM_INTENSET_STOPPED_Msk;
  NVIC_SetPriority(PDM_IRQn, 6);
  NVIC_ClearPendingIRQ(PDM_IRQn);
  NVIC_EnableIRQ(PDM_IRQn);
  NRF_PDM->ENABLE = 1;
  NRF_PDM->TASKS_START = 1;

  recStage = "capture";
  uint32_t deadline = millis() + ms + 1000;
  while (!pdmDone && (int32_t)(millis() - deadline) < 0) delay(5);
  bool ok = pdmDone;
  if (!ok) NRF_PDM->TASKS_STOP = 1;
  delay(2);
  NRF_PDM->ENABLE = 0;
  NRF_PDM->INTENCLR = 0xFFFFFFFF;
  NVIC_DisableIRQ(PDM_IRQn);
  NRF_PDM->PSEL.CLK = 0xFFFFFFFF;
  NRF_PDM->PSEL.DIN = 0xFFFFFFFF;
  digitalWrite(PIN_PDM_PWR, LOW);
  pinMode(PIN_PDM_CLK, INPUT);
  sd_clock_hfclk_release();
  led(false, false, false);
  if (!ok) return false;

  // Время записи всех блоков -> пересчёт на длину клипа (проверка фактической частоты)
  clipDurUs = (uint64_t)(tLastUs - tFirstUs) * n / (chunksNeeded * CHUNK);
  clipLen = n;
  recStage = "done";
  clipId++;
  clipCrc = crc32((const uint8_t *)clip, clipLen * 2);
  clipReady = true;
  return true;
}


// Диагностика линии данных микрофона: тактируем PDM и читаем P0.16 как GPIO.
// Живой микрофон сам выставляет 0/1 (результат не зависит от подтяжки);
// мёртвый/обесточенный — линия повторяет подтяжку.
static void diagLine(Src src, bool micPower, bool clockOn, nrf_gpio_pin_pull_t pull, const char *name) {
  uint32_t din = g_ADigitalPinMap[PIN_PDM_DIN];
  uint32_t pwr = g_ADigitalPinMap[PIN_PDM_PWR];
  nrf_gpio_cfg(pwr, NRF_GPIO_PIN_DIR_OUTPUT, NRF_GPIO_PIN_INPUT_CONNECT, NRF_GPIO_PIN_NOPULL,
               NRF_GPIO_PIN_S0S1, NRF_GPIO_PIN_NOSENSE);
  if (micPower) nrf_gpio_pin_set(pwr); else nrf_gpio_pin_clear(pwr);
  nrf_gpio_cfg_input(din, pull);
  delay(100);
  if (clockOn) {
    sd_clock_hfclk_request();
    uint32_t running = 0, t = millis();
    while (!running && millis() - t < 100) sd_clock_hfclk_is_running(&running);
    pinMode(PIN_PDM_CLK, OUTPUT);
    digitalWrite(PIN_PDM_CLK, LOW);
    NRF_PDM->INTENCLR = 0xFFFFFFFF;
    NRF_PDM->PSEL.CLK = g_ADigitalPinMap[PIN_PDM_CLK];
    NRF_PDM->PSEL.DIN = din;
    NRF_PDM->PDMCLKCTRL = PDM_PDMCLKCTRL_FREQ_1280K;
    NRF_PDM->RATIO = PDM_RATIO_RATIO_Ratio80 << PDM_RATIO_RATIO_Pos;
    NRF_PDM->MODE = (PDM_MODE_OPERATION_Mono << PDM_MODE_OPERATION_Pos) | ((uint32_t)micEdge << PDM_MODE_EDGE_Pos);
    NRF_PDM->SAMPLE.PTR = (uint32_t)pdmScratch;
    NRF_PDM->SAMPLE.MAXCNT = CHUNK;
    NRF_PDM->ENABLE = 1;
    NRF_PDM->TASKS_START = 1;
    delay(50);
  }
  uint32_t ones = 0, trans = 0, last = nrf_gpio_pin_read(din);
  const uint32_t N = 200000;
  for (uint32_t i = 0; i < N; i++) {
    uint32_t v = nrf_gpio_pin_read(din);
    ones += v;
    trans += (v != last);
    last = v;
  }
  uint32_t pwrOut = nrf_gpio_pin_out_read(pwr), pwrIn = nrf_gpio_pin_read(pwr);
  uint32_t clkIn = nrf_gpio_pin_read(g_ADigitalPinMap[PIN_PDM_CLK]);
  if (clockOn) {
    NRF_PDM->TASKS_STOP = 1;
    delay(2);
    NRF_PDM->ENABLE = 0;
    NRF_PDM->PSEL.CLK = 0xFFFFFFFF;
    NRF_PDM->PSEL.DIN = 0xFFFFFFFF;
    pinMode(PIN_PDM_CLK, INPUT);
    sd_clock_hfclk_release();
  }
  nrf_gpio_pin_clear(pwr);
  nrf_gpio_cfg_input(din, NRF_GPIO_PIN_NOPULL);
  char out[128];
  snprintf(out, sizeof out, "DIAG %s pwr=%d clk=%d ones=%lu/%lu trans=%lu pwr_out=%lu pwr_in=%lu clk_in=%lu",
           name, micPower, clockOn, (unsigned long)ones, (unsigned long)N, (unsigned long)trans,
           (unsigned long)pwrOut, (unsigned long)pwrIn, (unsigned long)clkIn);
  say(src, out);
}

static void diag(Src src) {
  diagLine(src, true, true, NRF_GPIO_PIN_PULLDOWN, "on_clk_pulldown");
  diagLine(src, true, true, NRF_GPIO_PIN_PULLUP, "on_clk_pullup");
  diagLine(src, true, false, NRF_GPIO_PIN_PULLDOWN, "on_noclk_pulldown");
  diagLine(src, true, false, NRF_GPIO_PIN_PULLUP, "on_noclk_pullup");
  diagLine(src, false, true, NRF_GPIO_PIN_PULLDOWN, "off_clk_pulldown");
  diagLine(src, false, true, NRF_GPIO_PIN_PULLUP, "off_clk_pullup");
  say(src, "DIAG end");
}


static void pdmStart(int16_t *first, uint32_t maxcnt) {
  sd_clock_hfclk_request();  // точная частота: кварц HFXO
  uint32_t running = 0, t = millis();
  while (!running && millis() - t < 100) sd_clock_hfclk_is_running(&running);
  pinMode(PIN_PDM_PWR, OUTPUT);
  digitalWrite(PIN_PDM_PWR, HIGH);
  pinMode(PIN_PDM_CLK, OUTPUT);
  digitalWrite(PIN_PDM_CLK, LOW);
  pinMode(PIN_PDM_DIN, INPUT);
  NRF_PDM->PSEL.CLK = g_ADigitalPinMap[PIN_PDM_CLK];
  NRF_PDM->PSEL.DIN = g_ADigitalPinMap[PIN_PDM_DIN];
  NRF_PDM->PDMCLKCTRL = PDM_PDMCLKCTRL_FREQ_1280K;
  NRF_PDM->RATIO = PDM_RATIO_RATIO_Ratio80 << PDM_RATIO_RATIO_Pos;
  NRF_PDM->MODE = (PDM_MODE_OPERATION_Mono << PDM_MODE_OPERATION_Pos) | ((uint32_t)micEdge << PDM_MODE_EDGE_Pos);
  NRF_PDM->GAINL = micGain;
  NRF_PDM->GAINR = micGain;
  NRF_PDM->SAMPLE.PTR = (uint32_t)first;
  NRF_PDM->SAMPLE.MAXCNT = maxcnt;
  NRF_PDM->EVENTS_STARTED = 0;
  NRF_PDM->EVENTS_STOPPED = 0;
  NRF_PDM->EVENTS_END = 0;
  NRF_PDM->INTENSET = PDM_INTENSET_STARTED_Msk | PDM_INTENSET_STOPPED_Msk;
  NVIC_SetPriority(PDM_IRQn, 6);
  NVIC_ClearPendingIRQ(PDM_IRQn);
  NVIC_EnableIRQ(PDM_IRQn);
  NRF_PDM->ENABLE = 1;
  NRF_PDM->TASKS_START = 1;
}

static void pdmStop() {
  NRF_PDM->TASKS_STOP = 1;
  delay(2);
  NRF_PDM->ENABLE = 0;
  NRF_PDM->INTENCLR = 0xFFFFFFFF;
  NVIC_DisableIRQ(PDM_IRQn);
  NRF_PDM->PSEL.CLK = 0xFFFFFFFF;
  NRF_PDM->PSEL.DIN = 0xFFFFFFFF;
  digitalWrite(PIN_PDM_PWR, LOW);
  pinMode(PIN_PDM_CLK, INPUT);
  sd_clock_hfclk_release();
}

static void streamStatus(const char *tag) {
  char out[96];
  snprintf(out, sizeof out, "%s sent=%lu dropped=%lu", tag, (unsigned long)(sSent - S_WARMUP_CHUNKS),
           (unsigned long)sDropped);
  say(SRC_BLE, out);
}

static bool streamStart() {
  if (bleConn == BLE_CONN_HANDLE_INVALID) return false;
  if (streaming) {  // повторный STREAM после переподключения: продолжаем тот же поток, seq не сбрасываем
    sLostLinkMs = 0;
    streamStatus("RESUMED");
    return true;
  }
  BLEConnection *conn = Bluefruit.Connection(bleConn);
  if (!conn || conn->getMtu() < S_CHUNK * 2 + 4 + 3) {
    char out[48];
    snprintf(out, sizeof out, "ERR mtu=%u need=%lu", conn ? conn->getMtu() : 0, (unsigned long)(S_CHUNK * 2 + 7));
    say(SRC_BLE, out);
    return false;
  }
  sStarted = 0;
  sSent = S_WARMUP_CHUNKS;
  sDropped = 0;
  sLastStatMs = millis();
  streaming = true;
  pdmStart(clipBuf, S_CHUNK);
  led(false, true, false);
  char out[96];
  snprintf(out, sizeof out, "STREAM rate=%lu chunk=%lu fmt=s16le seq=u32", (unsigned long)SAMPLE_RATE,
           (unsigned long)S_CHUNK);
  say(SRC_BLE, out);
  return true;
}

static void streamStop() {
  if (!streaming) return;
  pdmStop();
  streaming = false;
  led(false, false, bleConn != BLE_CONN_HANDLE_INVALID);
  streamStatus("STOPPED");
}

// Отправить готовые блоки, не блокируя loop надолго.
static void streamPump() {
  if (!streaming || flashRec) return;
  if (bleConn == BLE_CONN_HANDLE_INVALID) {
    // Связь пропала (например, капа во рту): микрофон пишет дальше в кольцо, старое вытесняется
    // и считается потерянным; после переподключения хост шлёт STREAM и поток продолжается.
    if (!sLostLinkMs) sLostLinkMs = millis();
    if (millis() - sLostLinkMs > S_ORPHAN_MS) { streamStop(); sLostLinkMs = 0; return; }
    uint32_t ready = sStarted ? sStarted - 1 : 0;
    if (ready - sSent > S_RING - 3) { uint32_t skip = ready - sSent - (S_RING / 2); sDropped += skip; sSent += skip; }
    return;
  }
  uint8_t pkt[4 + S_CHUNK * 2];
  for (int burst = 0; burst < 8; burst++) {
    uint32_t ready = sStarted ? sStarted - 1 : 0;  // блоки 0..ready-1 записаны целиком
    if (sSent >= ready) break;
    if (ready - sSent > S_RING - 3) {  // кольцо догнало отправку: честно пропускаем, seq покажет дыру
      uint32_t skip = ready - sSent - (S_RING / 2);
      sDropped += skip;
      sSent += skip;
    }
    uint32_t seq = sSent - S_WARMUP_CHUNKS;
    memcpy(pkt, &seq, 4);
    memcpy(pkt + 4, clipBuf + (sSent % S_RING) * S_CHUNK, S_CHUNK * 2);
    if (!dataChr.notify(bleConn, pkt, sizeof pkt)) break;  // очередь радио полна — попробуем позже
    sSent++;
  }
  if (millis() - sLastStatMs >= 1000) {
    sLastStatMs = millis();
    streamStatus("STAT");
  }
}


// ---------- запись во внешний флеш (QSPI P25Q16H, 2 МБ) ----------
// Используем только верхний 1 МБ: нижняя часть — файловая система CIRCUITPY исходной прошивки капы.
// Сектор 0 области — заголовок клипа, дальше PCM s16le.
#define P25Q16H_DEV { .total_size = (1UL << 21), .start_up_time_us = 5000, .manufacturer_id = 0x85, \
  .memory_type = 0x60, .capacity = 0x15, .max_clock_speed_mhz = 32, .quad_enable_bit_mask = 0x02, \
  .has_sector_protection = false, .supports_fast_read = true, .supports_qspi = true, \
  .supports_qspi_writes = true, .write_status_register_split = false, .single_status_byte = false, .is_fram = false }
static const SPIFlash_Device_t kFlashDev[] = {P25Q16H_DEV};
Adafruit_FlashTransport_QSPI flashTransport;
Adafruit_SPIFlash flash(&flashTransport);
static bool flashOk = false;
static const uint32_t F_BASE = 0x100000, F_SIZE = 0x100000, F_AUDIO = F_BASE + 4096;
static const uint32_t F_MAX_SAMPLES = (F_SIZE - 4096) / 2;  // ≈32.6 с
static const uint32_t F_MAGIC = 0x55564631;                 // "1FVU"
struct FlashHdr { uint32_t magic, id, samples, crc, dropped, durUs, rate; };
static FlashHdr fHdr;
static uint8_t fPage[4096];

static bool flashInit() {
  if (!flashOk) flashOk = flash.begin(kFlashDev, 1);
  return flashOk;
}

static uint32_t crc32Update(uint32_t c, const uint8_t *p, size_t n) {
  c = ~c;
  while (n--) { c ^= *p++; for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u))); }
  return ~c;
}

// Записать ms миллисекунд во флеш, начав через delayMs (время положить капу в рот). Связь не нужна.
static void flashRecord(Src src, uint32_t ms, uint32_t delayMs) {
  char out[128];
  if (!flashInit()) { say(src, "ERR flash"); return; }
  uint32_t n = (uint64_t)ms * SAMPLE_RATE / 1000;
  if (!n || n > F_MAX_SAMPLES) { say(src, "ERR frec ms"); return; }
  uint32_t bytes = 4096 + n * 2, blocks = (bytes + 65535) / 65536;
  led(true, false, true);
  for (uint32_t b = 0; b < blocks; b++) flash.eraseBlock(F_BASE / 65536 + b);
  snprintf(out, sizeof out, "FARM ms=%lu delay=%lu", (unsigned long)ms, (unsigned long)delayMs);
  say(src, out);
  delay(delayMs);
  // PDM в кольцо (как поток), писатель — здесь же
  sStarted = 0;
  uint32_t next = S_WARMUP_CHUNKS, written = 0, dropped = 0, fill = 0, crc = 0;
  streaming = true;
  flashRec = true;
  pdmStart(clipBuf, S_CHUNK);
  led(false, true, false);
  uint32_t t0 = 0, deadline = millis() + ms + 3000;
  while (written < n && (int32_t)(millis() - deadline) < 0) {
    uint32_t ready = sStarted ? sStarted - 1 : 0;
    if (next >= ready) { yield(); continue; }
    if (!t0) t0 = micros();
    if (ready - next > S_RING - 3) { uint32_t skip = ready - next - S_RING / 2; dropped += skip; next += skip; }
    const uint8_t *src8 = (const uint8_t *)(clipBuf + (next % S_RING) * S_CHUNK);
    uint32_t take = min((uint32_t)S_CHUNK, n - written) * 2;
    for (uint32_t i = 0; i < take; i++) {
      fPage[fill++] = src8[i];
      if (fill == sizeof fPage) {
        flash.writeBuffer(F_AUDIO + written * 2 + i + 1 - fill, fPage, fill);
        crc = crc32Update(crc, fPage, fill);
        fill = 0;
      }
    }
    written += take / 2;
    next++;
  }
  uint32_t dur = micros() - t0;
  pdmStop();
  streaming = false;
  flashRec = false;
  if (fill) { flash.writeBuffer(F_AUDIO + written * 2 - fill, fPage, fill); crc = crc32Update(crc, fPage, fill); }
  flash.waitUntilReady();
  // проверка: читаем обратно и сверяем CRC
  uint32_t crcBack = 0;
  for (uint32_t off = 0; off < written * 2; off += sizeof fPage) {
    uint32_t k = min((uint32_t)sizeof fPage, written * 2 - off);
    flash.readBuffer(F_AUDIO + off, fPage, k);
    crcBack = crc32Update(crcBack, fPage, k);
  }
  fHdr = {F_MAGIC, ++clipId, written, crc, dropped, dur, SAMPLE_RATE};
  flash.writeBuffer(F_BASE, (const uint8_t *)&fHdr, sizeof fHdr);
  flash.waitUntilReady();
  led(false, false, bleConn != BLE_CONN_HANDLE_INVALID);
  snprintf(out, sizeof out, "FDONE id=%lu samples=%lu crc=%08lx dropped=%lu dur_us=%lu verify=%s",
           (unsigned long)fHdr.id, (unsigned long)written, (unsigned long)crc, (unsigned long)dropped,
           (unsigned long)dur, crc == crcBack ? "ok" : "BAD");
  say(SRC_BLE, out);  // хост мог быть отключён — он спросит FINFO после переподключения
  if (src == SRC_USB) say(SRC_USB, out);
}

static bool flashHdrLoad() {
  if (!flashInit()) return false;
  flash.readBuffer(F_BASE, (uint8_t *)&fHdr, sizeof fHdr);
  return fHdr.magic == F_MAGIC && fHdr.samples && fHdr.samples <= F_MAX_SAMPLES;
}

static void flashInfo(Src src) {
  char out[128];
  if (!flashHdrLoad()) { say(src, "FINFO none"); return; }
  snprintf(out, sizeof out, "FINFO id=%lu samples=%lu crc=%08lx dropped=%lu dur_us=%lu rate=%lu packets=%lu",
           (unsigned long)fHdr.id, (unsigned long)fHdr.samples, (unsigned long)fHdr.crc, (unsigned long)fHdr.dropped,
           (unsigned long)fHdr.durUs, (unsigned long)fHdr.rate, (unsigned long)((fHdr.samples + S_CHUNK - 1) / S_CHUNK));
  say(src, out);
}

// Выгрузить пакеты [start, start+count) по BLE: тот же формат [seq u32][240 Б], что и поток.
static void flashGet(uint32_t start, uint32_t count) {
  if (!flashHdrLoad()) { say(SRC_BLE, "ERR noclip"); return; }
  uint32_t total = (fHdr.samples + S_CHUNK - 1) / S_CHUNK;
  if (count == 0 || start + count > total) count = total > start ? total - start : 0;
  uint8_t pkt[4 + S_CHUNK * 2];
  uint32_t sent = 0, retries = 0;
  for (uint32_t seq = start; seq < start + count;) {
    if (bleConn == BLE_CONN_HANDLE_INVALID) return;
    memset(pkt + 4, 0, S_CHUNK * 2);
    uint32_t off = seq * S_CHUNK * 2, k = min((uint32_t)S_CHUNK * 2, fHdr.samples * 2 - off);
    memcpy(pkt, &seq, 4);
    flash.readBuffer(F_AUDIO + off, pkt + 4, k);
    if (!dataChr.notify(bleConn, pkt, sizeof pkt)) {  // всегда полный пакет; хвост — нули, хост режет по samples
      if (++retries > 3000) { say(SRC_BLE, "ERR notify"); return; }
      delay(1);
      continue;
    }
    retries = 0;
    seq++;
    sent++;
  }
  char out[64];
  snprintf(out, sizeof out, "FEND start=%lu count=%lu total=%lu", (unsigned long)start, (unsigned long)sent,
           (unsigned long)total);
  say(SRC_BLE, out);
}

static void clipHeader(char *buf, size_t sz) {
  snprintf(buf, sz, "CLIP %lu %lu %lu %08lx %lu", (unsigned long)clipId, (unsigned long)SAMPLE_RATE,
           (unsigned long)clipLen, (unsigned long)clipCrc, (unsigned long)clipDurUs);
}

static void sendUsb() {
  char h[96];
  clipHeader(h, sizeof h);
  Serial.println(h);
  const uint8_t *p = (const uint8_t *)clip;
  size_t left = clipLen * 2;
  while (left) {
    size_t k = min(left, (size_t)512);
    size_t w = Serial.write(p, k);
    p += w;
    left -= w;
    if (!Serial) return;
  }
  Serial.flush();
  snprintf(h, sizeof h, "\nEND %lu", (unsigned long)clipId);
  Serial.println(h);
}

static void sendBle() {
  if (bleConn == BLE_CONN_HANDLE_INVALID) return;
  BLEConnection *conn = Bluefruit.Connection(bleConn);
  uint16_t mtu = conn ? conn->getMtu() : 23;
  uint16_t payload = mtu - 3 - 2;
  payload &= ~1u;  // целые отсчёты
  char h[96];
  clipHeader(h, sizeof h);
  statChr.notify(bleConn, h, strlen(h));
  uint8_t pkt[247];
  const uint8_t *p = (const uint8_t *)clip;
  size_t left = clipLen * 2;
  uint16_t seq = 0;
  uint32_t retries = 0;
  while (left) {
    if (bleConn == BLE_CONN_HANDLE_INVALID) return;  // разрыв: хост увидит неполный клип
    size_t k = min(left, (size_t)payload);
    pkt[0] = seq & 0xff;
    pkt[1] = seq >> 8;
    memcpy(pkt + 2, p, k);
    if (!dataChr.notify(bleConn, pkt, k + 2)) {  // буфер полон — повтор, но не бесконечно
      if (++retries > 2000) { statChr.notify(bleConn, "ERR notify", 10); return; }
      delay(2);
      continue;
    }
    retries = 0;
    p += k;
    left -= k;
    seq++;
  }
  snprintf(h, sizeof h, "END %lu %u", (unsigned long)clipId, seq);
  statChr.notify(bleConn, h, strlen(h));
}

static void handle(Src src, char *line) {
  char out[128];
  while (*line == ' ') line++;
  if (!strncmp(line, "INFO", 4)) {
    snprintf(out, sizeof out, "INFO fw=%s rate=%lu max_ms=%lu gain=0x%02x edge=%u warmup=%lu", FW_VERSION,
             (unsigned long)SAMPLE_RATE, (unsigned long)(MAX_SAMPLES * 1000 / SAMPLE_RATE), micGain,
             micEdge, (unsigned long)WARMUP_SAMPLES);
    say(src, out);
  } else if (!strncmp(line, "STREAM", 6)) {
    if (src != SRC_BLE) { say(src, "ERR stream only over BLE"); return; }
    streamStart();
  } else if (!strncmp(line, "FREC", 4)) {
    if (streaming) { say(src, "ERR streaming"); return; }
    char *e;
    uint32_t ms = strtoul(line + 4, &e, 10);
    uint32_t dl = strtoul(e, nullptr, 10);
    flashRecord(src, ms ? ms : 10000, min(dl, (uint32_t)30000));
  } else if (!strncmp(line, "FINFO", 5)) {
    flashInfo(src);
  } else if (!strncmp(line, "FGET", 4)) {
    if (src != SRC_BLE) { say(src, "ERR fget only over BLE"); return; }
    char *e;
    uint32_t st = strtoul(line + 4, &e, 10);
    uint32_t cnt = strtoul(e, nullptr, 10);
    flashGet(st, cnt);
  } else if (!strncmp(line, "STOP", 4)) {
    if (streaming) streamStop(); else say(src, "OK idle");
  } else if (streaming) {
    say(src, "ERR streaming");  // во время потока — только STOP
  } else if (!strncmp(line, "REC", 3)) {
    uint32_t ms = strtoul(line + 3, nullptr, 10);
    if (!ms) ms = 2000;
    say(src, "BUSY");
    if (!record(ms)) {
      snprintf(out, sizeof out, "ERR rec stage=%s chunks=%lu/%lu", recStage,
               (unsigned long)chunksStarted, (unsigned long)chunksNeeded);
      say(src, out);
      return;
    }
    if (src == SRC_USB) sendUsb(); else sendBle();
  } else if (!strncmp(line, "GET", 3)) {
    if (!clipReady) { say(src, "ERR noclip"); return; }
    if (src == SRC_USB) sendUsb(); else sendBle();
  } else if (!strncmp(line, "OTA", 3)) {
    say(src, "OK ota");  // загрузчик поднимет BLE DFU (AdaDFU)
    delay(200);
    enterOTADfu();
  } else if (!strncmp(line, "UF2", 3)) {
    say(src, "OK uf2");  // диск XIAO-SENSE для восстановления по USB
    delay(200);
    enterUf2Dfu();
  } else if (!strncmp(line, "GAIN", 4)) {
    long g = strtol(line + 4, nullptr, 0);
    if (g < 0 || g > 0x50) { say(src, "ERR gain 0..80"); return; }
    micGain = g;
    snprintf(out, sizeof out, "OK gain=0x%02x", micGain);
    say(src, out);
  } else if (!strncmp(line, "EDGE", 4)) {
    micEdge = strtoul(line + 4, nullptr, 10) ? PDM_MODE_EDGE_LeftRising : PDM_MODE_EDGE_LeftFalling;
    snprintf(out, sizeof out, "OK edge=%u", micEdge);
    say(src, out);
  } else if (!strncmp(line, "DIAG", 4)) {
    diag(src);
  } else if (!strncmp(line, "PING", 4)) {
    say(src, "PONG");
  } else {
    say(src, "ERR cmd");
  }
}

static void onCtrlWrite(uint16_t conn, BLECharacteristic *chr, uint8_t *data, uint16_t len) {
  (void)chr;
  if (bleCmdPending) return;
  len = min(len, (uint16_t)(sizeof(bleCmd) - 1));
  memcpy(bleCmd, data, len);
  bleCmd[len] = 0;
  bleConn = conn;
  bleCmdPending = true;  // выполняем в loop(), не в контексте BLE-задачи
}

static void onConnect(uint16_t conn) {
  bleConn = conn;
  BLEConnection *c = Bluefruit.Connection(conn);
  c->requestPHY();
  c->requestDataLengthUpdate();
  c->requestMtuExchange(247);
  led(false, false, true);
}

static void onDisconnect(uint16_t conn, uint8_t reason) {
  (void)conn; (void)reason;
  bleConn = BLE_CONN_HANDLE_INVALID;  // поток остановит streamPump() в loop
  led(false, false, false);
}

static void setupBle() {
  Bluefruit.configPrphBandwidth(BANDWIDTH_MAX);
  Bluefruit.begin(1, 0);
  Bluefruit.setTxPower(8);  // максимум nRF52840: сигнал из рта сильно ослабляется тканями
  Bluefruit.setName("UmitVoice");
  Bluefruit.Periph.setConnectCallback(onConnect);
  Bluefruit.Periph.setDisconnectCallback(onDisconnect);
  Bluefruit.Periph.setConnInterval(6, 12);  // 7.5–15 мс
  Bluefruit.Periph.setConnSupervisionTimeoutMS(4000);  // короткие замирания радио не рвут связь

  bledfu.begin();
  bledis.setManufacturer("Umit Voice Lab");
  bledis.setModel("XIAO nRF52840 Sense");
  bledis.setFirmwareRev(FW_VERSION);
  bledis.begin();

  audioSvc.begin();
  ctrlChr.setProperties(CHR_PROPS_WRITE | CHR_PROPS_WRITE_WO_RESP);
  ctrlChr.setPermission(SECMODE_NO_ACCESS, SECMODE_OPEN);
  ctrlChr.setMaxLen(sizeof(bleCmd) - 1);
  ctrlChr.setWriteCallback(onCtrlWrite);
  ctrlChr.begin();
  statChr.setProperties(CHR_PROPS_NOTIFY);
  statChr.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  statChr.setMaxLen(128);
  statChr.begin();
  dataChr.setProperties(CHR_PROPS_NOTIFY);
  dataChr.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
  dataChr.setMaxLen(244);
  dataChr.begin();

  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(audioSvc);
  Bluefruit.ScanResponse.addName();
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(160, 480);
  Bluefruit.Advertising.setFastTimeout(30);
  Bluefruit.Advertising.start(0);
}

void setup() {
  pinMode(LED_RED, OUTPUT);
  pinMode(LED_GREEN, OUTPUT);
  pinMode(LED_BLUE, OUTPUT);
  led(false, false, false);
  // ВАЖНО: VBAT_ENABLE (P0.14) не поднимаем в HIGH — по вики это опасно для P0.31 при зарядке.
  Serial.begin(115200);
  setupBle();
}

void loop() {
  static char usbLine[64];
  static uint8_t usbLen = 0;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (usbLen) { usbLine[usbLen] = 0; handle(SRC_USB, usbLine); usbLen = 0; }
    } else if (usbLen < sizeof(usbLine) - 1) {
      usbLine[usbLen++] = ch;
    }
  }
  if (bleCmdPending) {
    handle(SRC_BLE, bleCmd);
    bleCmdPending = false;
  }
  if (streaming) {
    streamPump();
    delay(1);
  } else {
    delay(2);
  }
}
