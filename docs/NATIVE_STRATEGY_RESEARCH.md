# federal-incentive-radar: Veri önce, strateji sonra

Bu eklenti **araştırma amaçlıdır**; mevcut işlem stratejileri, PAPER veri
kayıtları, immutable deney saatleri, prod gate, Telegram ve broker ayarlarına
dokunmaz. Her gün Actions ile kendi mevcut kaynak kanıtını okur.

**Asıl veri kaynağı:** data dalında H083 forward + event_watch ve ekonomik istihbarat.

**Repo içi ekonomik mantık:** H083 iki-aylık PAPER rotasyonu ve beş pre-registered 20 NYSE event-alpha hipotezi kesinlikle ayrı.

**Bloke terfi kriteri:** NYSE SKIPPED, COMPLETED_RESEARCH forward ayı değildir; olayların ilk bilindiği zaman ve fiyat kapsaması korunur.

Gösterge/olay tekil fikirleri ve yalnızca ekonomik olarak anlamlı tamamlayıcı
eşleştirmeler, sürümü sabitlenmiş quant_superlab araştırma kataloğundan
çalıştırılır. Şimdilik bu kombinasyonlar yalnız tasarım kuyruğudur, **gerçek
strateji backtestleri değildir**. Kaynak verinin doğrudan doğrulanmış
olgunlaşmış sonuçları varsa yerel çalışmada ölçülür; yoksa hiçbir kazanç
veya kazanma oranı uydurulmaz.

**Kanıt saklama:** `research/strategy-mesh-evidence` ayrık dalında
`observations/strategy_mesh/observations.jsonl`; SHA-256 zinciri,
as-of zaman damgası, veri kaynak SHA'ları ve benzersiz verinin ayıklanması.
Aynı veriyi tekrar çalıştırmak yeni örnek yaratmaz. Değişen aynı-tarihli
veri ayrı revizyon sayılır; eski sonuçlar üzerine yazılmaz. Kaynak zamanının
geri sarılması hata üretir. Ayrıca 90 gün tutulan Actions JSON ve Markdown
raporları oluşur.

**Araştırmanın sıradaki aşaması:** repo içinde gerçekten yeterli gerçek
gözlem biriktikten sonra ilk gözlem anında sabitlenen sinyal ailesi,
kontrol grubu, tarihsel PIT ve risk/maliyet testleri, zaman sıralı bağımsız
OOS, gerçekçi fill ve ayrıca bağımsız forward değerlendirilmeli.
Başarı koşulları repo ekonomisine göre ayrı kalacak. Ancak o zaman
önce bağımsız PAPER değerlendirilebilir. Bu iş akışının kendisi asla
PAPER_ACCEPT, LIVE_ACCEPT, kurumsal alpha veya emir üretmez.

**Teknik güvenlik:** Üretim dosyalarını değiştirmez; yalnız kendi
reposunda ayrık araştırma dalına ve kendi Actions artifact'ına veri yazar.
Araştırma kodu `quant_superlab` kaynak commit'ine pinli:
`b5ca02a12d58730ac29b84badef8601b898540fe`. Diğer repo API'larına veya özel kaynaklara yazma yetkisi yoktur.
`Actions > Native data-first strategy research (NO ORDERS)` üzerinden
`workflow_dispatch` ile manuel başlatılabilir; günlük cron best effort.


## Ortak kapsam ve kaynak politikası

`research_scope.json` içinde 8 boyutun yerel uygulama parmak izi bulunur. Kodun varlığı tamamlanmış deney veya ACCEPT değildir. Ana strateji değişmez; eksik veya gözlenemeyen boyut açık kalır.
