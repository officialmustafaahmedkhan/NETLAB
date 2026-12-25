import json
from app.catalog.loader import list_devices

REQUIRED_SERVER_IDS = {
    'server-pt','server-tower','server-rack','server-blade','server-database','server-file',
    'server-web','server-dns','server-dhcp','server-mail','server-cloud'
}
REQUIRED_WAN_IDS = {
    'wan-router','isp-router','dsl-modem-pt','cable-modem-pt','serial-wan-device','cellular-gateway',
    'router-4g-5g','satellite-gateway','isp-cloud','wan-cloud','cloud-pt'
}
REQUIRED_IOT_IDS = {
    'iot-temperature','iot-humidity','iot-motion','iot-smoke','iot-smart-camera','iot-light','iot-door',
    'iot-fan','iot-smart-hvac','iot-smart-meter','iot-plc','iot-raspberry-pi','iot-microcontroller',
    'iot-gateway','iot-smart-appliance'
}
REQUIRED_INFRA_IDS = {
    'switch-l2','switch-l3','switch-core','switch-distribution','switch-access','router-enterprise',
    'asa-5505','firewall-pt','accesspoint-pt','wlc-pt','hub-pt','bridge-pt','repeater-pt','network-controller'
}

def test_catalog_has_required_phase1_profiles():
    devices = list_devices()
    ids = {d['id'] for d in devices}
    assert len(ids) == len(devices)
    missing = (REQUIRED_SERVER_IDS | REQUIRED_WAN_IDS | REQUIRED_IOT_IDS | REQUIRED_INFRA_IDS) - ids
    assert not missing, f'missing required profiles: {sorted(missing)}'

def test_servers_have_distinct_non_generic_icons():
    devices = {d['id']: d for d in list_devices()}
    generic = {'server'}
    for sid in REQUIRED_SERVER_IDS:
        d = devices[sid]
        assert d['category'] == 'Servers'
        assert d['icon'] not in generic
        assert d['engine_kind'] in ('host','server','generic')

def test_new_profiles_have_ports_and_capabilities():
    devices = {d['id']: d for d in list_devices()}
    for sid in ['server-tower','wan-router','iot-temperature','switch-l3','network-controller']:
        d = devices[sid]
        assert d['ports'], sid
        assert isinstance(d.get('capabilities'), dict)
        assert d.get('device_type')
        assert d.get('engine_kind')
