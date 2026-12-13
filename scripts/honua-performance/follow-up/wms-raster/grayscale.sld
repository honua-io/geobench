<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor version="1.0.0" xmlns="http://www.opengis.net/sld">
  <NamedLayer>
    <Name>bench_raster</Name>
    <UserStyle>
      <Title>GeoBench UInt16 grayscale</Title>
      <FeatureTypeStyle>
        <Rule>
          <RasterSymbolizer>
            <ColorMap type="ramp">
              <ColorMapEntry color="#000000" quantity="0" opacity="0"/>
              <ColorMapEntry color="#000000" quantity="1" opacity="1"/>
              <ColorMapEntry color="#808080" quantity="1024" opacity="1"/>
              <ColorMapEntry color="#ffffff" quantity="2047" opacity="1"/>
            </ColorMap>
          </RasterSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>
