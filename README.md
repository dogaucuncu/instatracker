<div align="center">

# 📊 InstaTracker

**Instagram takipçi değişikliklerini her taramada kaydeden, yerel çalışan açık kaynak araç.**

[![Python](https://img.shields.io/badge/Python-3.14-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.135-009688?style=for-the-badge&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![SQLite](https://img.shields.io/badge/SQLite-3-003B57?style=for-the-badge&logo=sqlite&logoColor=white)](https://sqlite.org)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=for-the-badge)](LICENSE)

</div>

---

## 🌟 Özellikler

| Özellik | Açıklama |
|---|---|
| 👋 **Takipten Çıkanlar** | Listede görünmeyen hesap hâlâ aktifse Instagram'a "seni takip ediyor mu?" diye ayrıca sorulur; listede bir kez görünmemek tek başına "takipten çıktı" kaydı yazdırmaz |
| 🚫 **Engelleyenler** | Profiline erişimi kesilen hesapları listeler (aşağıdaki nota bakın) |
| ⛔ **Hesap Kapatanlar** | Devre dışı bırakılan / silinen hesapları gösterir |
| ⚠️ **Hâlâ Takip Ettiklerim** | Sizi takipten çıkmasına rağmen hâlâ takip ettiğiniz kişiler |
| 🆕 **Yeni Takipçiler** | İlk taramadan sonra gelen takipçiler |
| 🕐 **Tarama Geçmişi** | Tüm geçmiş taramaların detaylı özeti |
| 🔄 **Karşılaştırmalı Analiz** | Her taramada önceki snapshot ile karşılaştırma |
| 🔒 **Yerel Kayıt** | Kayıtlar ve oturum yalnızca bu bilgisayarda tutulur; uygulama yalnızca Instagram'ın kendisiyle konuşur (profil fotoğrafları da Instagram'dan yüklenir) |

> **Engelleme ile hesap kapatma her zaman ayırt edilemez.** Instagram'ın mobil API'si, sizi engelleyen bir hesaba da silinmiş bir hesaba da aynı cevabı ("bulunamadı") verir. Bu durumdaki hesaplar **Kapatanlar** altında görünür; yani "Engelleyenler" listesi eksik olabilir. Ayırt etmek web arayüzüne ayrıca istek atmayı gerektirir, bu da hesabın kısıtlanma riskini artırdığı için bilerek yapılmaz.
>
> **Tarih tek bir an değil, bir aralıktır.** Instagram takipten çıkmanın zamanını kaydetmez; gösterilen aralık, kişinin son görüldüğü tarama ile yokluğunun fark edildiği tarama arasıdır.

---

## 🚀 Kurulum

### Gereksinimler

- **Windows** ve internet bağlantısı (yalnızca ilk çalıştırmada)
- Python kurmanıza **gerek yok**: `start.bat`, [uv](https://docs.astral.sh/uv/) ile Python 3.14'ü ve bağımlılıkları kendisi kurar

### Windows — Tek Tıkla Başlat

```
start.bat dosyasına çift tıklayın.
```

`start.bat` otomatik olarak:
1. uv yoksa bir kez kurar (elle kurmak isterseniz: `winget install astral-sh.uv`)
2. Python 3.14'ü ve `backend/requirements.txt`'teki **sabit sürümleri** kurar. Bunlar önbelleğe alınır, sonraki açılışlar bir saniyenin altında sürer ve internet gerektirmez
3. Sunucuyu başlatır; sunucu hazır olunca sayfa tarayıcıda açılır

Norton gibi HTTPS trafiğini yeniden imzalayan bir antivirüs varsa ek ayar gerekmez: `start.bat` uv'ye Windows sertifika deposuna güvenmesini söyler (`UV_SYSTEM_CERTS=1`), sertifika doğrulaması açık kalır.

Bağımlılık sürümünü yükseltmek için `backend/requirements.txt`'teki satırı değiştirmeniz yeterli; `start.bat` bir sonraki açılışta yeni sürümü kurar.

### Manuel Kurulum (uv olmadan; Linux / macOS / Windows)

Python 3.14 (en az 3.11; Pillow 13 ve instagrapi 3.2 bunu istiyor) gerekir.

```bash
# 1. Repoyu klonla
git clone https://github.com/dogaucuncu/instatracker.git
cd instatracker

# 2. Sanal ortam oluştur (önerilen)
python -m venv venv

# Linux/macOS:
source venv/bin/activate

# Windows:
venv\Scripts\activate

# 3. Bağımlılıkları yükle
pip install -r backend/requirements.txt

# 4. Sunucuyu başlat
cd backend
python -m uvicorn main:app --host 127.0.0.1 --port 8000

# 5. Tarayıcıda aç
# http://localhost:8000
```

---

## 📖 Kullanım

### Web Arayüzü (Önerilen)

1. **Giriş Yap** — Instagram kullanıcı adı ve şifreni gir
   - 2FA (SMS / TOTP / Cihaz Onayı) tam desteklenir
   - Instagram bunun dışında bir güvenlik doğrulaması isterse telefondaki Instagram'dan onaylanır; uygulama sizin yerinize cevap vermez
   - Şifre hiçbir yerde saklanmaz

2. **İlk Tarama** — "Şimdi tara" düğmesine bas
   - Mevcut takipçi listeniz kaydedilir (karşılaştırma zemini)
   - İlk taramada karşılaştırma yapılmaz

3. **Sonraki Taramalar** — Dilediğinde tekrar tara
   - Önceki tarama ile karşılaştırılır
   - Takipten çıkanlar, yeni gelenler tespit edilir

4. **Aksiyon Al** — "Hâlâ takip ediyorsun" yazanları onay penceresinden takipten çıkar

**Tarama hakkında:**
- Bir tarama **birkaç dakika** sürer. İstekler arasında bilerek beklenir; hızlandırmak hesabın kısıtlanmasına yol açar.
- İki tarama arasında **en az 20 dakika** olmalı (`backend/config.py` → `MIN_SCAN_INTERVAL_MINUTES`). Arka arkaya tam liste çekmek Instagram'ın "Daha Sonra Tekrar Dene" kısıtlamasının en yaygın sebebidir. Bu kural hem web arayüzü hem CLI için geçerlidir.
- Tarama sunucuda çalışır: sayfayı yenileseniz ya da tarayıcı sekmesini kapatıp yeniden açsanız da devam eder ve arayüz kaldığı yerden izler. `start.bat` penceresini kapatırsanız sunucuyla birlikte tarama da durur; yarıda kalan tarama geçmişte "Hata" olarak görünür ve hiçbir kayıt bırakmaz.
- Listeden kaybolan her kişi, gerçekten ayrıldığından emin olmak için Instagram'a tek tek sorulur. Bir taramada **en çok 25 kişi** sorgulanır (`MAX_PERSON_CHECKS_PER_SCAN`); kalanlar sonraki taramalarda denetlenir.
- İlk taramada liste eksik gelirse (profildeki takipçi sayısının çok altında) yine kaydedilir, ama kaç kişinin eksik olduğu söylenir. Eksik kalanlar sonraki taramalarda listeye girince "yeni takipçi" sayılmaz.
- Liste bir anda olağandışı kısalırsa, profildeki takipçi sayısıyla karşılaştırılır. Liste eksik gelmişse tarama hiçbir şey kaydetmeden durur ve kimse tek tek sorgulanmaz. Takip ettiklerinizin listesi eksik gelirse tarama sürer, ama önceki liste ve "Hâlâ takip ediyorsun" işaretleri korunur.
- Tarama sürerken takipten çıkma, giriş ve çıkış yapılamaz (aynı anda Instagram'a iki işlem gitmez); tarama bitince tekrar deneyin.
- Instagram oturumu tarama sırasında sona ererse uygulama giriş ekranına döner; kayıtlarınız yerinde kalır.
- İnternet yokken de açılır ve kayıtlar okunur. Kayıtlı oturum bu yüzden sona ermiş sayılmaz; şifre yalnızca Instagram oturumu kapattıysa sorulur.

### Terminal (CLI) Kullanımı

CLI, web arayüzüyle aynı veritabanını ve oturumu kullanır (oturum açık olan hesabın veritabanını). Aşağıdaki komutlar Manuel Kurulum'daki sanal ortamı varsayar. uv ile çalıştırmak için `python cli.py ...` yerine `uv run --no-project --python 3.14 --with-requirements requirements.txt -- python cli.py ...` yazın.

```bash
cd backend

# Giriş yap
python cli.py login

# Giriş durumunu ve hesap bilgilerini göster
python cli.py status

# Tarama yap
python cli.py scan

# Takipten çıkanları listele
python cli.py unfollowers

# Engelleyenleri listele
python cli.py blockers

# Hesap kapatanları listele
python cli.py deactivated

# Yeni takipçileri listele
python cli.py new-followers

# İstatistikleri göster
python cli.py stats

# Belirli bir kullanıcıyı takipten çık
python cli.py unfollow <kullanici_adi>

# Çıkış yap
python cli.py logout
```

- Listeleme komutları (`unfollowers`, `stats`, `status` …) yalnızca kayıtlı verileri, tamamını gösterir; Instagram'a istek atmaz, internet olmadan da çalışır.
- Tarihler bilgisayarın saat diliminde, "iki tarama arası" aralık olarak gösterilir (Instagram takipten çıkma anını kaydetmez).
- Girişte Instagram telefondan onay isterse CLI bekler; onayladıktan sonra "evet" demen yeterli. Geçerli bir oturum varsa yeniden şifre sorulmaz.
- `unfollow`, adını değiştirmiş birini de bulur: kayıtlarda o ad yoksa ya da birden çok kişide geçiyorsa Instagram'a tek bir istekle kimde olduğunu sorar. Taramalar da kayıtlardaki adları güncel listelere göre yeniler.
- Web arayüzünde tarama sürerken CLI'den tarama, takipten çıkma, giriş ve çıkış yapılamaz (ve tersi). Sayfayı açtığınızda ya da "Şimdi tara" dediğinizde CLI'de bir tarama sürüyorsa arayüz onu izler ve bitince sonucunu bildirir.
- Hata ayrıntıları terminale değil `data/cli.log` dosyasına yazılır. Bir komut başarısız olursa çıkış kodu 1, Ctrl+C ile durdurulursa 130 olur.

---

## 🏗️ Proje Yapısı

```
instatracker/
├── backend/
│   ├── main.py                  # FastAPI uygulama giriş noktası, güvenlik başlıkları ve köken kontrolleri
│   ├── config.py                # Yapılandırma sabitleri (bekleme süreleri, cihaz profili)
│   ├── database.py              # SQLite veri katmanı
│   ├── models.py                # Pydantic modelleri
│   ├── cli.py                   # Komut satırı arayüzü
│   ├── requirements.txt         # Çalışma bağımlılıkları (sabit sürümler)
│   ├── requirements-dev.txt     # Test ve tip denetimi bağımlılıkları
│   ├── pyrightconfig.json       # Tip denetimi ayarları
│   ├── routes/
│   │   ├── auth.py              # Giriş / 2FA / çıkış endpoint'leri
│   │   ├── tracker.py           # Tarama endpoint'leri
│   │   └── dashboard.py         # İstatistik, liste ve takipten çıkarma endpoint'leri
│   ├── services/
│   │   ├── ig_client.py         # Sertleştirilmiş instagrapi istemcisi (parmak izi/başlık düzeltmeleri)
│   │   ├── instagram_service.py # Instagram API iletişimi (instagrapi)
│   │   └── tracker_service.py   # Karşılaştırma & olay tespiti
│   └── tests/                   # pytest testleri (ağa ve gerçek veritabanına dokunmaz)
├── frontend/
│   ├── index.html               # Tek sayfa uygulama
│   ├── css/style.css            # Stiller
│   ├── fonts/                   # Public Sans (yerelden sunulur, CDN kullanılmaz)
│   └── js/
│       ├── app.js               # Arayüz mantığı
│       └── api.js               # Backend API istemcisi
├── data/                        # Çalışma zamanı verisi (git'e eklenmez)
│   ├── instatracker-<id>.db     # Her Instagram hesabının kendi SQLite veritabanı
│   ├── session.json             # Instagram oturum dosyası
│   └── cli.log                  # CLI hata günlüğü
├── .claude/verify.sh            # Testler + tip denetimi (tek komut)
├── start.bat                    # Windows tek tıkla başlatıcı (uv)
└── README.md
```

---

## 🛠️ Teknoloji Yığını

| Katman | Teknoloji |
|---|---|
| **Backend** | Python 3.14, FastAPI, Uvicorn |
| **Ortam / Bağımlılıklar** | [uv](https://docs.astral.sh/uv/) |
| **Instagram API** | [instagrapi](https://github.com/subzeroid/instagrapi) (gayri resmi) |
| **Veritabanı** | SQLite (WAL modu, yerel) |
| **Frontend** | Vanilla HTML / CSS / JavaScript |
| **CLI** | Click + Rich |
| **Test / Tip Denetimi** | pytest, pyright |

---

## 🔒 Gizlilik & Güvenlik

- ✅ Tüm veriler **yalnızca kendi bilgisayarınızda** saklanır
- ✅ Şifreniz hiçbir zaman veritabanına yazılmaz
- ✅ Instagram oturumu `data/session.json` dosyasında yerel olarak tutulur; Linux ve macOS'ta `data/` klasörü bilgisayarın diğer kullanıcılarına kapatılır (Windows'ta kullanıcı klasörünüzün içindeyse zaten kapalıdır). Çıkış yapınca oturum bilgileri silinir, cihaz kimliği kalır: sonraki giriş Instagram'ın tanıdığı aynı telefondan gelir
- ✅ Her Instagram hesabının kayıtları ayrı bir dosyada tutulur (`data/instatracker-<hesap-id>.db`); hesap değiştirince listeler birbirine karışmaz
- ✅ Kayıt dosyası sınırsız büyümez: yalnızca son 30 taramanın listeleri saklanır (olaylar ve tarama geçmişi silinmez)
- ✅ İstekler arasında rastgele bekleme, sayfalar arası "okuma molası" ve taramalar arasında zorunlu bekleme süresi ile bot tespiti azaltılır
- ✅ Yalnızca mobil (private) API kullanılır; oturum çerezi hiçbir zaman web arayüzüne taşınmaz
- ✅ TLS sertifikaları doğrulanır (işletim sistemi sertifika deposu + certifi)
- ✅ Sunucu yalnızca bu bilgisayardan erişilebilir (`127.0.0.1`); `localhost` / `127.0.0.1` dışındaki adresler reddedilir (DNS rebinding koruması)
- ✅ Başka bir sitenin sayfası, siz o sayfadayken uygulamaya değişiklik isteği gönderemez (köken kontrolü)
- ✅ Katı içerik güvenlik politikası (CSP): Instagram'dan gelen hiçbir metin sayfada kod olarak çalıştırılamaz

> **`data/` klasörü `.gitignore`'a eklenmiştir.** Oturum bilgileriniz ve takipçi verileriniz asla GitHub'a yüklenmez.

---

## ⚠️ Yasal Uyarı

Bu uygulama, Instagram'ın **resmi API'sini değil**, üçüncü taraf bir kütüphane olan [`instagrapi`](https://github.com/subzeroid/instagrapi)'yi kullanmaktadır.

- Instagram'ın [Kullanım Koşulları](https://help.instagram.com/581066165581870)'na aykırı olabilir.
- Yoğun kullanımda hesabınız **geçici kısıtlama veya kalıcı ban** yiyebilir.
- Bu yazılımı kullanarak doğabilecek tüm riskleri kendiniz kabul etmiş olursunuz.
- Geliştirici herhangi bir sorumluluk kabul etmemektedir.

---

## 🧪 Geliştirme

Testler ve tip denetimi tek komutla çalışır (Windows'ta Git Bash ile):

```bash
bash .claude/verify.sh
```

Betik uv varsa onu kullanır ve `backend/requirements-dev.txt`'teki sabit sürümlerle önce `pytest`, sonra `pyright` çalıştırır. Testler ağa ve gerçek veritabanına dokunmaz: Instagram katmanı taklit edilir, veritabanı geçici bir dosyadır.

Bağımlılıklar tam sürümle sabitlenmiştir. Sürüm yükseltmeleri Dependabot'un açtığı pull request'lerle gelir; elle yükseltmek için `requirements.txt`'teki satırı değiştirmek yeterlidir.

---

## 🤝 Katkıda Bulunma

Pull request'ler memnuniyetle karşılanır!

1. Bu repoyu fork'layın
2. Yeni bir branch oluşturun (`git checkout -b feature/yeni-ozellik`)
3. Değişikliklerinizi commit edin (`git commit -m 'feat: yeni özellik eklendi'`)
4. Branch'inizi push edin (`git push origin feature/yeni-ozellik`)
5. Pull Request açın

---

## 📄 Lisans

Bu proje [MIT Lisansı](LICENSE) altında dağıtılmaktadır.

---

<div align="center">
  <sub>⭐ Projeyi beğendiyseniz yıldız vermeyi unutmayın!</sub>
</div>
