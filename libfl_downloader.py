from selenium import webdriver
import base64
import json
import logging
import os
import re
from urllib.parse import urlsplit

import requests
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.wait import WebDriverWait
from tqdm import tqdm

from abstract_lib_downloader import LibraryDownloader


class LIBFLDownloader(LibraryDownloader):
    URL_LOGIN = "https://lk.libfl.ru"
    URL_BOOK = "https://catalog.libfl.ru/Bookreader/Viewer?%s&view_mode=HQ#page/%s/mode/1up"

    URL_CDN = "https://cdn.libfl.ru/books/"
    HEADERS = {
        "referer": "https://catalog.libfl.ru/"
    }
    current_section = "LIBFL"
    queue = None
    page_from = 1
    # LIBFL CDN has exhibited repeated read timeouts under concurrent loads.
    # Use one request at a time until the server's behavior is verified.
    PARALLEL_FILES = 1
    CDN_CONNECT_TIMEOUT = 10
    CDN_READ_TIMEOUT = 60

    def __init__(self, config):
        self.init_authorized_access(config)

        options = webdriver.ChromeOptions()
        options.add_argument("--disable-features=VizDisplayCompositor")
        options.add_argument("--disable-gpu")
        # Run Chrome visibly when diagnosing browser verification pages.
        # Default behavior remains headless for existing users.
        if os.environ.get("LIBFL_SHOW_BROWSER") != "1":
            options.add_argument("--headless")
            options.add_argument("--window-position=-10000,-10000")
        self.driver = webdriver.Chrome(options=options)
        logging.info("Initialized driver")

    # ChromeDriver is closed once by sources.download() in its finally block.
    # Do NOT also call driver.quit() from __del__: after a successful download,
    # this sends a second request to an already stopped driver and causes
    # urllib3 Retry / WinError 10061 messages in the application log.

    def download_book(self, book_id, queue, page_from=1):
        error_text = None
        try:
            self.queue = queue
            self.create_folders(book_id)
            self.page_from = page_from
            self.make_pause()
            self.open_site()
            self.download_pages(book_id)
        except Exception as exc:
            # Never include raw Selenium exception text or full CDN URLs: they
            # may contain access tokens. Our own LIBFL errors are safe.
            if isinstance(exc, RuntimeError) and str(exc).startswith("LIBFL:"):
                error_text = str(exc)
            else:
                error_text = f"LIBFL: ошибка {type(exc).__name__}"
            logging.error("%s", error_text)
        return error_text, os.path.abspath(self.folder)

    def open_site(self):
        self.driver.get(self.URL_LOGIN)
        element_username = self.driver.find_element(by=By.NAME, value="login")
        element_username.clear()
        element_username.send_keys(self.login)
        element_password = self.driver.find_element(by=By.NAME, value="password")
        element_password.clear()
        element_password.send_keys(self.password)
        wait = WebDriverWait(self.driver, self.PAUSE_SEC)
        element_button_ok = wait.until(
            expected_conditions.element_to_be_clickable(
                (By.NAME, "submit")))

        element_button_ok.click()

    def download_pages(self, book_id):
        cookies = self.driver.get_cookies()
        cookies_str = ";".join([c["name"] + "=" + c["value"] for c in cookies])

        book_url = self.URL_BOOK % (book_id, self.page_from)
        self.make_pause()
        match = None
        details = []
        pattern = r"(?:var|let|const)\s+exemplar\s*=\s*(\{.+?\})\s*;"

        # First use the normal HTTP layer. Search the raw HTML: unlike text
        # extracted by HTML parsers, it reliably includes inline <script> code.
        for attempt in range(2):
            try:
                response = self.get_page_content(
                    book_url, additional_headers={"Cookie": cookies_str}
                )
            except requests.RequestException:
                logging.info("LIBFL: просмотрщик недоступен через HTTP; пробуем Chrome")
                break
            match = re.search(pattern, response.text, re.S)
            if match:
                break

            actual_url = urlsplit(response.url)
            page_title = re.search(
                r"<title[^>]*>(.*?)</title>", response.text, re.I | re.S
            )
            title = re.sub(r"\s+", " ", page_title.group(1)).strip() if page_title else "(нет)"
            details.append(
                f"HTTP {response.status_code}, "
                f"адрес={actual_url.netloc}{actual_url.path}, "
                f"заголовок={title[:100]!r}"
            )
            if attempt == 0:
                self.make_pause()

        if not match:
            # Cookies gathered on lk.libfl.ru may not authorize requests to
            # catalog.libfl.ru. Let the same browser session open the viewer.
            try:
                logging.info("LIBFL: получаем данные книги через Chrome")
                self.driver.get(book_url)
                match = WebDriverWait(self.driver, 15).until(
                    lambda driver: re.search(pattern, driver.page_source, re.S)
                )
            except Exception as exc:
                details.append(f"Chrome: {type(exc).__name__}")

        if not match:
            raise RuntimeError(
                "LIBFL: не найдены данные книги (var exemplar). "
                "Возможно, не выполнен вход или изменился просмотрщик. "
                "Проверка: " + "; ".join(details)
            )

        book_data = match.group(1).strip()
        book_data_structured = json.loads(book_data)
        hq = book_data_structured["Path_HQ"]
        jpeg_files = book_data_structured["JPGFiles"]
        self.last_page = len(jpeg_files)
        logging.info("LIBFL: найдены данные книги (%s страниц)", self.last_page)

        # Also align the backup requests client with the authenticated browser.
        self.sync_browser_session()
        completed = self.page_from - 1

        def fetch(i):
            filename = str(i).zfill(4) + ".jpg"
            full_filename = os.path.join(self.folder, filename)
            reused = self.file_ready(full_filename)
            if not reused:
                image_link = self.URL_CDN + hq + jpeg_files[i - 1]
                self.download_cdn_image(image_link, full_filename, i)
            return reused

        def on_done(i, reused):
            nonlocal completed
            completed += 1
            self.report_progress(completed, self.last_page, reused=reused)

        # Single-worker mode is intentional: CDP commands operate on the browser
        # session and must not run concurrently from worker threads.
        self.parallel(range(self.page_from, self.last_page + 1), fetch, on_done=on_done)
        logging.info("LIBFL: скачивание завершено (%s страниц)", self.last_page)

    def sync_browser_session(self):
        """Share only LIBFL CDN cookies and the browser UA with HTTP fallback."""
        session = self.http_session()
        try:
            agent = self.driver.execute_script("return navigator.userAgent")
            language = self.driver.execute_script("return navigator.language")
            if agent:
                session.headers["User-Agent"] = agent
            if language:
                session.headers["Accept-Language"] = language
            cookies = self.driver.execute_cdp_cmd("Storage.getCookies", {})["cookies"]
            count = 0
            for cookie in cookies:
                domain = cookie.get("domain", "").lower()
                if domain.lstrip(".") not in {"libfl.ru", "cdn.libfl.ru"}:
                    continue
                session.cookies.set(
                    cookie["name"], cookie["value"],
                    domain=domain, path=cookie.get("path", "/"),
                    secure=cookie.get("secure", False),
                )
                count += 1
            logging.debug("LIBFL: резервная HTTP-сессия готова (%s cookies)", count)
        except Exception as exc:
            logging.warning(
                "LIBFL: не удалось синхронизировать cookies Chrome (%s)",
                type(exc).__name__,
            )

    def download_image_via_chrome(self, url, filename):
        """Use Chrome's *own* authenticated network stack, not requests.

        Chrome DevTools Protocol Network.loadNetworkResource returns a stream
        for an actual browser network request, with browser-context cookies.
        This experimental CDP method may be unavailable on older Chrome builds.
        Don't write or log cookies, page URLs or authorization tokens.
        """
        self.check_cancel()
        frame = self.driver.execute_cdp_cmd("Page.getFrameTree", {})
        frame_id = frame["frameTree"]["frame"]["id"]
        result = self.driver.execute_cdp_cmd(
            "Network.loadNetworkResource",
            {
                "frameId": frame_id,
                "url": url,
                "options": {"disableCache": False, "includeCredentials": True},
            },
        )["resource"]
        status = result.get("httpStatusCode")
        if not result.get("success") or status not in (None, 200):
            raise RuntimeError(
                "Chrome CDN: запрос не удался: HTTP %s, %s"
                % (status, result.get("netErrorName", "unknown"))
            )
        handle = result.get("stream")
        if not handle:
            raise RuntimeError("Chrome CDN: сервер не предоставил поток данных")
        parts = []
        try:
            while True:
                self.check_cancel()
                chunk = self.driver.execute_cdp_cmd(
                    "IO.read", {"handle": handle, "size": 512 * 1024}
                )
                raw = chunk.get("data", "")
                if raw:
                    if not chunk.get("base64Encoded", False):
                        # Image bytes must be transported as base64 by CDP;
                        # rejecting other payloads avoids silent corruption.
                        raise ValueError("Chrome CDN: бинарный ответ без base64")
                    parts.append(base64.b64decode(raw, validate=True))
                if chunk.get("eof", False):
                    break
        finally:
            self.driver.execute_cdp_cmd("IO.close", {"handle": handle})
        self.save_downloaded_bytes(filename, b"".join(parts), "image")

    def download_cdn_image(self, url, filename, page_number):
        """Fetch one authorized image with bounded retries and useful diagnostics.

        Don't log image URLs: their paths/queries may contain access tokens.
        Existing good files remain on disk when a transfer fails, allowing resume.
        """
        # Browser mode uses the same Chrome session that opened the viewer.
        # This is closer to the successful manual browsing path than requests
        # and handles cookies/transport without copying credentials into logs.
        try:
            self.download_image_via_chrome(url, filename)
            if not getattr(self, "_chrome_cdn_reported", False):
                logging.info("LIBFL: получение изображений через Chrome работает")
                self._chrome_cdn_reported = True
            return
        except Exception as exc:
            logging.warning(
                "LIBFL: страница %s/%s: браузерный запрос не удался (%s), "
                "пробуем обычный HTTP-клиент",
                page_number, self.last_page, type(exc).__name__,
            )

        for attempt in range(1, self.RETRY_NUM + 1):
            self.check_cancel()
            try:
                response = self.http_get(
                    url,
                    headers=self.HEADERS,
                    timeout=(self.CDN_CONNECT_TIMEOUT, self.CDN_READ_TIMEOUT),
                )
            except requests.RequestException as exc:
                logging.warning(
                    "LIBFL: страница %s/%s: сбой CDN (%s), попытка %s/%s",
                    page_number, self.last_page, type(exc).__name__,
                    attempt, self.RETRY_NUM,
                )
                if attempt == self.RETRY_NUM:
                    raise RuntimeError(
                        f"LIBFL: не удалось получить страницу {page_number}/{self.last_page} "
                        f"с cdn.libfl.ru после {attempt} попыток "
                        f"({type(exc).__name__}). Уже скачанные страницы сохранены."
                    ) from exc
                self.retry_wait(attempt - 1)
                continue

            if response.status_code == 200:
                try:
                    # Reject HTML challenges or incomplete images even with HTTP 200.
                    self.save_downloaded_bytes(filename, response.content, "image")
                except ValueError as exc:
                    raise RuntimeError(
                        f"LIBFL: вместо изображения страницы {page_number}/{self.last_page} "
                        "CDN вернул некорректные данные. Возможно, требуется доступ "
                        "через просмотрщик или изменилась защита сайта."
                    ) from exc
                return

            if response.status_code not in (429, 500, 502, 503, 504):
                raise RuntimeError(
                    f"LIBFL: ошибка CDN HTTP {response.status_code} "
                    f"при скачивании страницы {page_number}/{self.last_page}."
                )
            logging.warning(
                "LIBFL: страница %s/%s: HTTP %s, попытка %s/%s",
                page_number, self.last_page, response.status_code,
                attempt, self.RETRY_NUM,
            )
            if attempt == self.RETRY_NUM:
                raise RuntimeError(
                    f"LIBFL: CDN возвращает HTTP {response.status_code} "
                    f"для страницы {page_number}/{self.last_page} после {attempt} попыток."
                )
            self.retry_wait(attempt - 1, response)
