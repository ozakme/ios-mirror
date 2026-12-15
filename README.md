# iPhone USB / Wi-Fi Yansıtıcı (QA & Test Mühendisleri İçin)

`libusb0`, `UsbDk`, Python veya Yönetici (Admin) izni gerektirmeden çalışan, kurumsal / EDR dostu, yerleşik **WebView2** masaüstü pencereli **%100 Türkçe** iPhone ekran yansıtma, dokunma/donanım tuşu kontrolü, video kayıt, ekran görüntüsü işaretleme ve canlı log aracıdır.

Çift VPN (şirket VPN + telefon VPN) senaryolarıyla uyumludur; çalışma zamanında harici tarayıcı, `.bat` veya `powershell.exe` başlatmaz.

## Hemen İndir (Kurulumsuz Windows)

Python veya geliştirme ortamı kurmadan doğrudan kullanmak için:

1. 👉 **[Son Sürümü İndir (GitHub Releases)](https://github.com/ozakme/ios-mirror/releases/latest)** sayfasından **`iPhoneYansitici-win64.zip`** dosyasını indirin.
2. ZIP dosyasını bir klasöre çıkarın (ör. `Masaüstü\iPhoneYansitici`).
3. **`iPhoneYansitici\iPhoneYansitici.exe`** dosyasına çift tıklayıp çalıştırın.

> Not: İlk kez USB ile bağlanacaksanız PC'de **iTunes** (Apple Mobile Device Service) kurulu olmalıdır. Sürücüsüz Wi-Fi RemotePairing ile aynı ağdan 6 haneli kodla da bağlanabilirsiniz.

---

## Özellikler

### Ekran Yansıtma & Performans
* **60 FPS Donanım Hızlandırmalı HEVC Akış:** `DisplayService` + WebCodecs (`VideoDecoder`) ile düşük gecikmeli, akıcı yansıtma (desteklemeyen cihazlarda otomatik PNG/JPEG yedek akış).
* **Hızlı Geçiş & Çözünürlük Koruması:** Xcode Mirror uyumlu eşlikçi ses oturumu, `8 MB` UDP tamponu, önleyici/durulma (settle) IDR tazeleme döngüsü, sıfır gecikmeli kare içi çözünürlük telafisi ve DPR uyumlu yüksek kaliteli (`high`) canvas çizimi.
* **USB & Wi-Fi RemotePairing Desteği:** Apple USB sürücüsü üzerinden kablo ile veya sürücüsüz 6 haneli kodla aynı Wi-Fi ağından eşleştirme.
* **Tek Tık Kalite Profilleri:** **Hızlı Test** (`540p · 60 FPS`), **Dengeli** (`720p · 60 FPS`) ve **Net SS** (`1080p · 30 FPS`).
* **Canlı Bağlantı Kalitesi Göstergesi:** Üst rozet ve yüzen araç çubuğunda anlık yeşil / sarı / kırmızı FPS, gecikme ve paket kaybı durumu.

### Vysor Tarzı Kontrol & Görünüm
* **Yerleşik Masaüstü Penceresi (`pywebview` / WebView2):** Harici tarayıcı açmadan tek pencerede temiz arayüz, özel uygulama ikonu ve sistem tepsisi desteği.
* **Her Zaman Üstte (Always-on-Top) & Pencereyi Sığdır:** Test adımlarını takip ederken pencereyi sabitleme ve telefonu boşluksuz tam oturtma.
* **Kenarlıksız (Borderless) Mod (`B`):** Telefon çerçevesini gizleyen ultra-minimal ham ekran modu.
* **USB / Wi-Fi Dokunma & Gerçek Donanım Tuşları (`IndigoHIDService`):** Fare ile tıklama/kaydırma + alt yüzen çubukta **Home**, **Uygulamalar (App Switcher)**, **Kilit**, **Ses -** ve **Ses +** tuşları.
* **İki Yönlü Pano Senkronizasyonu (`PC ⇄ iPhone`):** Tek tıkla PC panosundan iPhone'a metin gönderme, iPhone panosunu PC'ye çekme ve pencereye dönünce opsiyonel otomatik senkronizasyon.
* **Klavye Kısayolları:** `Ctrl+Shift+C` (ekran görüntüsü kopyala), `Ctrl+S` (kaydet), `R` (90° döndür), `F` (tam ekran), `B` (kenarlıksız mod).

### QA / Bug Raporlama Araçları
* **Tek Tıkla Ekran Kaydı (`.webm`):** Harici kurulum gerektirmeden doğrudan canvas üzerinden `MediaRecorder` ile canlı süre sayaçlı video kaydı ve otomatik `.webm` indirme.
* **Ekran Görüntüsü Üzerine Hızlı Çizim (Annotation):** Mevcut kareyi tam Retina çözünürlükte dondurup **Kutu**, **Ok**, **Serbest Çizim**, renk seçimi, **Geri Al / Temizle** sonrası tek tıkla **Panoya Kopyala** veya **PNG İndir** (ALM/Jira bug kaydı için).
* **Tek Tık Ekran Görüntüsü:** Doğrudan panoya **Kopyala** ve 2,75 MB altı sıkıştırılmış **İndir (.jpg)** butonları.

### Log Paneli, Geliştirici Modu & Tanılama
* **Kompakt & Sürüklenebilir Log Paneli:** Yatay (`col-resize`) ve `< 960px` dikey (`row-resize`) sürüklenebilir bölünmüş ekran (çift tıkla varsayılana sıfırlama).
* **Canlı Log Renklendirme & Hata Sayacı:** `Error`/`Fault` satırlarını kırmızı, `Warning` satırlarını sarı vurgulama; Log ikonunda canlı hata rozeti; filtreleme ve `.txt`/`.zip` dışa aktarım.
* **Shake Log & Çökme Raporları:** Tek satırda iPhone panosundan log alma/kopyalama/indirme, açılır-kapanır akordeon ile uygulama klasörü tarama ve `.ips`/`.crash` paket indirme.
* **Gömülü Geliştirici Modu & Saf Python Tanılama:** Gizli *Geliştirici Modu* anahtarını görünür yapma ve sıfır PowerShell çağrısı ile Windows Apple USB sürücüsü (`AppleUSB.inf` / `usbaapl64.sys`), `27015` portu ve servis tanılama.

---

## Klasör Yapısı

* **[usbmux-mirror/](usbmux-mirror/)** — Python backend (`ios_backend.py`, `server.py`, `app_main.py`), web arayüzü (`web/index.html`) ve tek paket derleme scripti (`build-tek.ps1`).
* **[Paylasim/](Paylasim/)** — Son kullanıcı dağıtım klasörü (`KULLANIM.txt` ve lokal derlenen `iPhoneYansitici/`). Derlenen ikili dosyalar Git deposuna dahil edilmez.

## Kurulum ve Derleme (Kaynak Koddan)

```powershell
cd usbmux-mirror
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

* **Tek tıkla Python + tarayıcı (Edge/varsayılan tarayıcı) modunda çalıştırmak için (`.exe` olmadan):**
  * Repo kökündeki **`iPhoneYansitici-Baslat.bat`** dosyasına çift tıklayın. (İlk açılışta veya başka bir bilgisayara taşındığında `.venv` ortamını ve `requirements-browser.txt` paketlerini otomatik hazırlar.)
* **Doğrudan çalıştırmak için:**
  ```powershell
  .\usbmux-mirror\.venv\Scripts\python.exe .\usbmux-mirror\app_main.py
  ```
* **Tek klasör (`--onedir`, UPX kapalı) `Paylasim\iPhoneYansitici\iPhoneYansitici.exe` derlemek için:**
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\usbmux-mirror\build-tek.ps1
  ```
