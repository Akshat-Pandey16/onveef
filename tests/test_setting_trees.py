"""Whole settings as nested dicts: read, edited and written back without losing anything."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from conftest import ALL_SERVICES, make_async_client, make_client, stub, stub_async
from onveef import envelopes, parsers
from onveef.exceptions import OnvifCapabilityMissingError

_CPPLUS = Path(__file__).parent / "fixtures" / "cpplus"
_MEDIA1 = {key: url for key, url in ALL_SERVICES.items() if key != "media2"}
_MEDIA2 = {key: url for key, url in ALL_SERVICES.items() if key != "media"}


def _recorded(name: str) -> str:
    return (_CPPLUS / f"{name}.xml").read_text(encoding="utf-8")


def _sent_tree(body: str, element: str) -> dict[str, Any]:
    """What a device would read out of the request ``body``, prefixes checked by the parser."""
    return parsers.parse_named_element(envelopes.build_envelope(body), element)


# -- reading ------------------------------------------------------------------------------


def test_a_tree_keeps_attributes_repeats_and_verbatim_text() -> None:
    xml = (
        '<R xmlns:tt="t"><tt:Item token="A" fixed="true"><tt:Name> x </tt:Name>'
        '<tt:Mode>ON</tt:Mode><tt:Mode>OFF</tt:Mode><tt:Zoom x="1"/>'
        '<tt:Note lang="en">hi</tt:Note><tt:Empty/></tt:Item><tt:Item>plain</tt:Item></R>'
    )
    assert parsers.element_trees(xml, "Item") == [
        {
            "@token": "A",
            "@fixed": "true",
            "Name": "x",
            "Mode": ["ON", "OFF"],
            "Zoom": {"@x": "1"},
            "Note": {"@lang": "en", "#text": "hi"},
            "Empty": "",
        },
        {"#text": "plain"},
    ]


@pytest.mark.parametrize("xml", ["", "<nope", "<R/>"])
def test_junk_gives_no_trees(xml: str) -> None:
    assert parsers.element_trees(xml, "Item") == []


def test_profiles_come_complete() -> None:
    client = make_client(_MEDIA1)
    stub(client, _recorded("GetProfiles"))
    trees = client.get_profiles_tree()
    assert [tree["@token"] for tree in trees] == [p["token"] for p in client.get_profiles()]
    assert set(trees[1]["VideoEncoderConfiguration"]["RateControl"]) == {
        "FrameRateLimit",
        "EncodingInterval",
        "BitrateLimit",
    }
    # Media1 cannot express this camera's H.265 main stream, so it reports half an encoder
    assert "RateControl" not in trees[0]["VideoEncoderConfiguration"]


def test_media2_profiles_come_complete() -> None:
    client = make_client(_MEDIA2)
    sent = stub(client, _recorded("Media2-GetProfiles"))
    trees = client.get_profiles_tree()
    assert "<trt2:GetProfiles>" in sent[0]
    assert "VideoEncoder" in trees[0]["Configurations"]


def test_a_single_profile_spelled_in_the_singular_is_read_too() -> None:
    client = make_client(_MEDIA1)
    stub(client, '<GetProfilesResponse><Profile token="P0"/></GetProfilesResponse>')
    assert client.get_profiles_tree() == [{"@token": "P0"}]


def test_configurations_and_options_name_their_category() -> None:
    client = make_client(_MEDIA1)
    sent = stub(client, _recorded("GetVideoEncoderConfigurations"))
    trees = client.get_configurations_tree(category="VideoEncoderConfiguration")
    assert "<trt:GetVideoEncoderConfigurations/>" in sent[0]
    assert len(trees) == len(client.get_video_encoder_configurations())

    sent = stub(client, _recorded("GetVideoEncoderConfigurationOptions-00000"))
    options = client.get_configuration_options_tree(
        category="VideoEncoderConfiguration", configuration_token="V<0", profile_token="P0"
    )
    assert (
        "<trt:GetVideoEncoderConfigurationOptions>"
        "<trt:ConfigurationToken>V&lt;0</trt:ConfigurationToken>"
        "<trt:ProfileToken>P0</trt:ProfileToken>"
        "</trt:GetVideoEncoderConfigurationOptions>"
    ) in sent[0]
    assert "H264" in options


def test_media2_options_come_as_one_tree_per_encoding() -> None:
    client = make_client(_MEDIA2)
    sent = stub(client, _recorded("Media2-GetVideoEncoderConfigurationOptions-00000"))
    options = client.get_configuration_options_tree(category="VideoEncoderConfiguration")
    assert "<trt2:GetVideoEncoderConfigurationOptions/>" in sent[0]
    assert isinstance(options, list)
    assert {option["Encoding"] for option in options} >= {"H264", "H265"}


def test_no_options_is_none() -> None:
    client = make_client(_MEDIA1)
    stub(client, "<GetMetadataConfigurationOptionsResponse/>")
    assert client.get_configuration_options_tree(category="MetadataConfiguration") is None


def test_the_other_trees_are_read_from_their_own_element() -> None:
    client = make_client(_MEDIA1)
    stub(client, _recorded("GetVideoSources"))
    assert client.get_video_sources_tree()[0]["@token"] == client.get_video_sources()[0]["token"]
    stub(client, _recorded("GetImagingSettings-00000"))
    assert "Brightness" in client.imaging_get_settings_tree(video_source_token="VS0")
    stub(
        client,
        "<GetConfigurationOptionsResponse><PTZConfigurationOptions><PTZTimeout><Min>PT1S</Min>"
        "</PTZTimeout></PTZConfigurationOptions></GetConfigurationOptionsResponse>",
    )
    options = client.ptz_get_configuration_options_tree(configuration_token="PTZ0")
    assert options == {"PTZTimeout": {"Min": "PT1S"}}
    stub(
        client,
        "<GetCapabilitiesResponse><Capabilities><Device><IO><RelayOutputs>2</RelayOutputs></IO>"
        "</Device></Capabilities></GetCapabilitiesResponse>",
    )
    assert client.get_capabilities_tree() == {"Device": {"IO": {"RelayOutputs": "2"}}}


# -- writing ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("recorded", "use_media2"),
    [
        ("GetVideoEncoderConfigurations", False),
        ("GetVideoSourceConfigurations", False),
        ("GetAudioEncoderConfigurations", False),
        ("Media2-GetVideoEncoderConfigurations", True),
        ("Media2-GetVideoSourceConfigurations", True),
        ("Media2-GetAudioEncoderConfigurations", True),
    ],
)
def test_a_recorded_configuration_survives_the_round_trip(recorded: str, use_media2: bool) -> None:
    category = recorded.removeprefix("Media2-").removeprefix("Get").removesuffix("s")
    trees = parsers.element_trees(_recorded(recorded), "Configurations")
    assert trees
    for tree in trees:
        body = envelopes.media_set_configuration_tree(
            category=category, configuration=tree, use_media2=use_media2
        )
        assert _sent_tree(body, "Configuration") == tree


def test_only_media1_is_told_to_persist() -> None:
    tree = {"@token": "T", "Name": "n"}
    media1 = envelopes.media_set_configuration_tree(
        category="MetadataConfiguration", configuration=tree, use_media2=False
    )
    assert media1 == (
        '<trt:SetMetadataConfiguration><trt:Configuration token="T"><tt:Name>n</tt:Name>'
        "</trt:Configuration><trt:ForcePersistence>true</trt:ForcePersistence>"
        "</trt:SetMetadataConfiguration>"
    )
    media2 = envelopes.media_set_configuration_tree(
        category="MetadataConfiguration", configuration=tree, use_media2=True
    )
    assert media2 == (
        '<trt2:SetMetadataConfiguration><trt2:Configuration token="T"><tt:Name>n</tt:Name>'
        "</trt2:Configuration></trt2:SetMetadataConfiguration>"
    )


def test_recorded_imaging_settings_survive_the_round_trip() -> None:
    tree = parsers.parse_named_element(_recorded("GetImagingSettings-00000"), "ImagingSettings")
    body = envelopes.imaging_set_settings_tree(video_source_token="VS0", settings=tree)
    assert "<timg:ImagingSettings><tt:" in body
    assert _sent_tree(body, "ImagingSettings") == tree


def test_nested_imaging_extensions_survive_the_round_trip() -> None:
    tree = {
        "Brightness": "50",
        "Extension": {
            "ImageStabilization": {"Mode": "AUTO"},
            "Extension": {"Extension": {"NoiseReduction": {"Level": "0.5"}}},
        },
    }
    body = envelopes.imaging_set_settings_tree(video_source_token="VS0", settings=tree)
    assert _sent_tree(body, "ImagingSettings") == tree


def test_an_event_filter_keeps_its_own_namespace() -> None:
    """In the ONVIF schema's namespace a device ignores the filter, and the stream goes quiet."""
    tree = {
        "@token": "M0",
        "Events": {
            "Filter": {
                "TopicExpression": {"@Dialect": "d", "#text": "tns1:RuleEngine//."},
                "MessageContent": {"@Dialect": "e", "#text": "x"},
            }
        },
    }
    body = envelopes.media_set_configuration_tree(
        category="MetadataConfiguration", configuration=tree, use_media2=False
    )
    assert '<wsnt:TopicExpression Dialect="d">tns1:RuleEngine//.</wsnt:TopicExpression>' in body
    assert "<wsnt:MessageContent" in body
    assert "<tt:Filter>" in body


def test_edited_values_are_written_the_way_xml_spells_them() -> None:
    body = envelopes.ptz_set_configuration_tree(
        configuration={
            "@token": 'P"0&',
            "@MoveRamp": 3,
            "@fixed": True,
            "@gone": None,
            "Name": "a<b>&",
            "Speed": {"PanTilt": {"@x": 0.5}, "Zoom": None},
            "Spaces": ["one", "two"],
            "On": False,
        },
        force_persistence=False,
    )
    assert body == (
        '<tptz:SetConfiguration><tptz:PTZConfiguration token=\'P"0&amp;\' MoveRamp="3" '
        'fixed="true"><tt:Name>a&lt;b&gt;&amp;</tt:Name><tt:Speed><tt:PanTilt x="0.5"></tt:PanTilt>'
        "</tt:Speed><tt:Spaces>one</tt:Spaces><tt:Spaces>two</tt:Spaces><tt:On>false</tt:On>"
        "</tptz:PTZConfiguration><tptz:ForcePersistence>false</tptz:ForcePersistence>"
        "</tptz:SetConfiguration>"
    )


def test_an_edited_configuration_goes_back_through_the_service_it_came_from() -> None:
    for services, prefix, recorded in (
        (_MEDIA1, "trt", "GetVideoEncoderConfigurations"),
        (_MEDIA2, "trt2", "Media2-GetVideoEncoderConfigurations"),
    ):
        client = make_client(services)
        stub(client, _recorded(recorded))
        tree = client.get_configurations_tree(category="VideoEncoderConfiguration")[0]
        tree["Quality"] = 3
        sent = stub(client, "<SetVideoEncoderConfigurationResponse/>")
        client.set_configuration_tree(category="VideoEncoderConfiguration", configuration=tree)
        assert f"<{prefix}:SetVideoEncoderConfiguration>" in sent[0]
        assert "<tt:Quality>3</tt:Quality>" in sent[0]
        if "Multicast" in tree:
            assert parsers.parse_named_element(sent[0], "Multicast") == tree["Multicast"]


def test_an_overlay_goes_back_as_it_came() -> None:
    client = make_client(_MEDIA1)
    osd = {
        "@token": "O1",
        "VideoSourceConfigurationToken": "VSC0",
        "Type": "Text",
        "Position": {"Type": "Custom", "Pos": {"@x": "0.1", "@y": "-0.2"}},
        "TextString": {"Type": "Plain", "PlainText": "Gate 1", "Extension": {"Vendor": "7"}},
    }
    sent = stub(client, "<SetOSDResponse/>")
    client.set_osd_tree(osd=osd)
    assert '<trt:SetOSD><trt:OSD token="O1">' in sent[0]
    assert parsers.parse_named_element(sent[0], "OSD") == osd
    with pytest.raises(OnvifCapabilityMissingError):
        make_client(_MEDIA2).set_osd_tree(osd=osd)


# -- device settings that came with them --------------------------------------------------


def test_discovery_mode() -> None:
    client = make_client()
    stub(client, "<R><DiscoveryMode>NonDiscoverable</DiscoveryMode></R>")
    assert client.get_discovery_mode() == "NonDiscoverable"
    sent = stub(client, "<SetDiscoveryModeResponse/>")
    client.set_discovery_mode(mode="Discoverable")
    assert "<tds:DiscoveryMode>Discoverable</tds:DiscoveryMode>" in sent[0]


def test_zero_configuration_is_set_per_interface() -> None:
    client = make_client()
    sent = stub(client, "<SetZeroConfigurationResponse/>")
    client.set_zero_configuration(token="eth0", enabled=False)
    assert (
        "<tds:InterfaceToken>eth0</tds:InterfaceToken><tds:Enabled>false</tds:Enabled>" in (sent[0])
    )


def test_digital_input_options() -> None:
    client = make_client()
    reply = (
        "<R><DigitalInputOptions><IdleState>closed</IdleState><IdleState>open</IdleState>"
        "</DigitalInputOptions></R>"
    )
    sent = stub(client, reply)
    options = client.get_digital_input_configuration_options()
    assert options == {"IdleState": ["closed", "open"]}
    client.get_digital_input_configuration_options(token="DI0")
    assert "<tmd:GetDigitalInputConfigurationOptions/>" in sent[0]
    assert "<tmd:Token>DI0</tmd:Token>" in sent[1]


def test_dns_servers_may_be_ipv6() -> None:
    client = make_client()
    sent = stub(client, "<SetDNSResponse/>")
    client.set_dns(
        from_dhcp=False,
        ipv4_servers=["192.0.2.1"],
        search_domains=["lan"],
        ipv6_servers=["2001:db8::1"],
    )
    assert (
        "<tds:SetDNS><tds:FromDHCP>false</tds:FromDHCP><tt:SearchDomain>lan</tt:SearchDomain>"
        "<tt:DNSManual><tt:Type>IPv4</tt:Type><tt:IPv4Address>192.0.2.1</tt:IPv4Address>"
        "</tt:DNSManual><tt:DNSManual><tt:Type>IPv6</tt:Type>"
        "<tt:IPv6Address>2001:db8::1</tt:IPv6Address></tt:DNSManual></tds:SetDNS>"
    ) in sent[0]


def test_ntp_servers_may_be_names() -> None:
    client = make_client()
    sent = stub(client, "<SetNTPResponse/>")
    client.set_ntp(from_dhcp=False, ipv4_servers=[], dns_names=["pool.example.org"])
    assert (
        "<tt:NTPManual><tt:Type>DNS</tt:Type><tt:DNSname>pool.example.org</tt:DNSname>"
        "</tt:NTPManual></tds:SetNTP>"
    ) in sent[0]


def test_a_reboot_returns_what_the_device_says() -> None:
    client = make_client()
    stub(
        client, "<SystemRebootResponse><Message>Rebooting in 30 s</Message></SystemRebootResponse>"
    )
    assert client.system_reboot() == "Rebooting in 30 s"
    stub(client, "<SystemRebootResponse/>")
    assert client.system_reboot() == ""


@pytest.mark.parametrize(
    ("answer", "needed"), [("true", True), ("1", True), ("false", False), ("", False)]
)
def test_a_network_change_says_whether_it_needs_a_reboot(answer: str, needed: bool) -> None:
    client = make_client()
    stub(client, f"<R><RebootNeeded>{answer}</RebootNeeded></R>")
    assert client.set_network_interface(token="eth0", enabled=True, dhcp=True) is needed


async def test_the_async_client_reads_edits_and_writes_the_same_trees() -> None:
    client = make_async_client(_MEDIA1)
    stub_async(client, _recorded("GetProfiles"))
    encoder = (await client.get_profiles_tree())[1]["VideoEncoderConfiguration"]
    encoder["Quality"] = 2
    sent = stub_async(client, "<R/>")
    await client.set_configuration_tree(
        category="VideoEncoderConfiguration", configuration=encoder, force_persistence=False
    )
    assert parsers.parse_named_element(sent[0], "Configuration") == {**encoder, "Quality": "2"}
    assert "<trt:ForcePersistence>false</trt:ForcePersistence>" in sent[0]
    stub_async(client, "<R><Message>bye</Message><RebootNeeded>true</RebootNeeded></R>")
    assert await client.system_reboot() == "bye"
    assert await client.set_network_interface(token="eth0", enabled=True, dhcp=True) is True
