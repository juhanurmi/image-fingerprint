""" Settings for the image downloading and processing """
# Minimun image size: ignore images smaller than 20KB
MIN_IMAGE_SIZE = 20480 # 20480 bytes

# Fingerprint configuration
SAMPLE_SIZE = 10240
TAIL_SIZE = 128
FINGERPRINT_VERSION = "sha256-prefix-10240-v2"

assert MIN_IMAGE_SIZE > 20000

# Tor SOCKS proxy for onion addresses
PROXIES = [ # socks5h or http or https
    {"http": "socks5h://127.0.0.1:9050", "https": "socks5h://127.0.0.1:9050"},
    #{"http": "socks5h://127.0.0.1:9050", "https": "socks5h://127.0.0.1:9050"},
    ]

#PROXIES = []
#for port in range(15000, 15100):
#    PROXIES.append({"http": f"http://127.0.0.1:{port}",
#                    "https": f"http://127.0.0.1:{port}"})

# Do not inherit environment proxies or .netrc credentials
TRUST_ENV = False

# Prevent redirects and image links between onion and clearnet
ALLOW_CROSS_NETWORK_REDIRECTS = False

# HTTP request limits
CONNECT_TIMEOUT = 120
READ_TIMEOUT = 120
MAX_REDIRECTS = 5

# Maximum HTML response size (2 MiB)
MAX_HTML_BYTES = 2 * 1024 * 1024

# Run only a local existing data comparison
ONLY_COMPARE_EXISTING_DATA = False

# Typical Tor Browser
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

# Data folder
DATA_FOLDER = "./data/" # end with a "/"
assert DATA_FOLDER.endswith("/")

# Define archive directories, ensuring they end with a "/"
ARCHIVE = ["./archive", "./sample"]  # Initial list
ARCHIVE = [dir if dir.endswith("/") else f"{dir}/" for dir in ARCHIVE]

# Only images, no HTML parsing
#HTML_PARSING = False
HTML_PARSING = True

# URL list file
URL_FILE = "urls.txt"

# List of local image files to test
TEST_IMAGES_FOLDER = "./test_images/"
assert TEST_IMAGES_FOLDER.endswith("/")

# Define the number of parallel download threads
MAX_THREADS = 10
assert MAX_THREADS > 0
assert MAX_THREADS < 110

# Max images per a domain to download
MAX_IMG_PER_DOMAIN = 30

# Repeat previously completed scans
FORCE_RESCAN = False

# Include historical unversioned fingerprints
COMPARE_LEGACY_HASHES = False

# Enable 128-byte sequence comparison
COMPARE_BYTE_SAMPLES = True
