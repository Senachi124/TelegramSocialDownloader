"""The fixed login destinations for the optional operator desktop."""

START = {
    'instagram': 'https://www.instagram.com/accounts/login/',
    'youtube': 'https://www.youtube.com/',
}

# Suffixes are matched only at DNS label boundaries. These are the first-party
# sign-in, frontend and media hosts used by the two dedicated browsers.
DOMAINS = {
    'instagram': ('instagram.com', 'cdninstagram.com', 'fbcdn.net',
                  'facebook.com', 'connect.facebook.net', 'auth.meta.com',
                  'accounts.meta.com', 'accountscenter.meta.com'),
    'youtube': ('youtube.com', 'youtu.be', 'accounts.google.com', 'googlevideo.com',
                'gstatic.com', 'lh3.googleusercontent.com', 'ytimg.com',
                'youtubei.googleapis.com', 'yt3.ggpht.com'),
}
