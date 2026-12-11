# iPhone USB Yansıtıcı (iTunes / Çift VPN Uyumlu)

`libusb0`, `UsbDk`, Python veya Yönetici (Admin) izni gerektirmeden yalnızca kurulu **iTunes (`Apple Mobile Device Service`)** üzerinden çalışan **%100 Türkçe** iPhone USB ekran yansıtma, Shake Log alma ve geliştirici modu açma araçlarıdır. Şirket VPN'i ve telefondaki VPN aktifken çalışır.

## Özellikler

* **Üst menüden sade kontrol:** Açılışta temiz ekran yansıtma alanı; **Araçlar**, **Geliştirici Modu** ve **Loglar** panelleri üst menüden açılıp kapanır.
* **Ekran Görüntüsü:** Ayrı **İndir (.jpg)** (2,75 MB altı sıkıştırılmış JPEG) ve doğrudan panoya **Kopyala** (`Ctrl+V`) butonları.
* **Shake Log & Cihaz Logu:** iPhone panosundan veya uygulama klasörlerinden tarih/saat damgalı UTF-8 `.txt` log indirme, canlı sistem logu ve çökme raporları (`.ips`/`.crash`).
* **Geliştirici Modu & Tanılama:** Gizli *Geliştirici Modu* anahtarını görünür yapma ve Windows Apple USB sürücüsü (`AppleUSB.inf` / `usbaapl64.sys`) ile `27015` portu tanılama.

## Düzenli Klasör Yapısı

* **[Paylasim/](Paylasim/)** — Dağıtım araçları (derlenen `.exe` ve `.zip` dosyaları Git deposuna dahil edilmez; lokal derlenir veya GitHub Releases üzerinden paylaşılır):
  * `iPhoneUsbmuxMirror.exe` — Ekran yansıtma, ekran görüntüsü (**İndir (.jpg)** / **Kopyala**), **Shake Log**, cihaz logu ve **Bağlantı Tanıla**.
  * `GelistiriciModuAc.exe` — Telefonda gizli olan *Geliştirici Modu* seçeneğini tek tıkla görünür yapar.
  * **[Tanilama.bat](Paylasim/Tanilama.bat)** / **[Tanilama.ps1](Paylasim/araclar/Tanilama.ps1)** — Uygulama açılmayan veya telefonu *Taşınabilir Aygıt* olarak gören PC'lerde `tani-raporu-*.txt` üretir.
  * **[KULLANIM.txt](Paylasim/KULLANIM.txt)** — Tüm senaryolar için kısa adım adım kontrol listesi.
* **[Start-UsbmuxMirror.bat](Start-UsbmuxMirror.bat)** / **[Start-GelistiriciModuAc.bat](Start-GelistiriciModuAc.bat)** — Akıllı Uygulama Denetimi açık geliştirici PC'lerinde yerel `.venv` üzerinden başlatır.
* **[usbmux-mirror/](usbmux-mirror/)** — Python kaynak kodu, web arayüzü ve derleme scriptleri.

## Kurulum ve Derleme (Kaynak Koddan)

```powershell
cd usbmux-mirror
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

* Geliştirici PC'sinde çalıştırmak için kök klasördeki **[Start-UsbmuxMirror.bat](Start-UsbmuxMirror.bat)** (veya **[Start-GelistiriciModuAc.bat](Start-GelistiriciModuAc.bat)**) dosyasını çalıştırın.
* Taşınabilir `.exe` dosyalarını `Paylasim\` içine derlemek için:
  * `powershell -NoProfile -ExecutionPolicy Bypass -File .\usbmux-mirror\build-exe.ps1`
  * `powershell -NoProfile -ExecutionPolicy Bypass -File .\usbmux-mirror\build-devmode-exe.ps1`
