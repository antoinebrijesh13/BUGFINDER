import os
import pytest
from requests.utils import should_bypass_proxies

@pytest.fixture(autouse=True)
def setup_and_teardown_env():
    original_no_proxy = os.environ.get('no_proxy')
    os.environ['no_proxy'] = '192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1,google.com:6000'
    yield
    if original_no_proxy is None:
        del os.environ['no_proxy']
    else:
        os.environ['no_proxy'] = original_no_proxy

def test_should_bypass_proxies():
    # Test with an IP within the no_proxy range
    assert should_bypass_proxies('http://192.168.0.1/', None) is True
    
    # Test with an IP outside the no_proxy range
    assert should_bypass_proxies('http://192.168.1.1/', None) is False

    # Test with a hostname that should bypass
    assert should_bypass_proxies('http://google.com:6000/', None) is True

    # Test with a hostname that should not bypass
    assert should_bypass_proxies('http://example.com/', None) is False
