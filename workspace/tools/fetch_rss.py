def parse_feed(xml_text):
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml_text)
    items = []

    for item in root.findall('channel/item'):
        title = item.find('title').text
        link = item.find('link').text
        items.append({'title': title, 'link': link})

    return items