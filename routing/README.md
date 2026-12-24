# Профили маршрутизации FargoVPN

Профиль для Happ и Incy собирается из [RU-Speede-VPN](https://github.com/SpeedeMiner/RU-Speede-VPN) и базы [GeoSite RU Light](https://github.com/SpeedeMiner/Geosite-ru-light). При каждой синхронизации из категории BLOCK исключается домен MapKit. Он продолжает совпадать с категорией RU и идёт напрямую.

Для Discord генератор добавляет в `ProxySites` домены приложения, шлюза, медиа и приглашений, а также точное имя хоста загрузки вложений. В `ProxyIp` добавляется [сеть Discord 66.22.192.0/18](https://rdap.db.ripe.net/ip/66.22.192.0/18). Общие сети CDN сохраняют маршрутизацию источника. Проверка останавливает публикацию при пересечении доменов Discord с блокирующими записями GeoSite.

После изменения правил обновите подписку и переподключите VPN. Для [голосовых соединений Discord](https://docs.discord.com/developers/topics/voice-connections) клиент должен передавать UDP через туннель. Адрес голосового сервера может находиться за пределами выделенной сети Discord. В этом случае для соединения по IP действуют общие правила профиля.

- [Профиль для подписок Happ и Incy](https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public/profile.json)
- [Ссылка для ручного импорта тестового профиля в Happ](https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public/navigator-test-happ.txt)
- [JSON тестового профиля](https://raw.githubusercontent.com/Menshikovivan/FargoVPN/main/routing/public/navigator-test.json)

GitHub Actions запрашивает синхронизацию каждые шесть часов. Если источник недоступен или проверка базы не проходит, подписка продолжает получать предыдущий профиль. Синхронизация учитывает SHA-256 базы [GeoIP](https://github.com/SpeedeMiner/Geoip-ru-server) и обработанной GeoSite. Изменение любой базы меняет версию профиля даже при прежних URL источника.

Оба профиля и серверный манифест ссылаются на одни и те же файлы. Имена баз содержат первые 32 символа SHA-256. Рядом с каждой активной базой публикуется файл `.dat.sha256` с полной контрольной суммой в [формате Incy](https://docs.incy.cc/examples/). Старые базы сохраняются для ранее выпущенных профилей.

Для локальной проверки без сети запустите `node --test routing/sync.test.mjs` из корня репозитория. Команда `node routing/sync.mjs` скачивает актуальные источники и обновляет локальные файлы в `routing/public/`.
