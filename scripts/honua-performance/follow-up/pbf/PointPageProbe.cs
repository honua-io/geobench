// Copy into the Honua.Protocols.GeoServices.UnitTests project for each revision.
using System.Collections.Immutable;
using System.Diagnostics;
using System.Security.Cryptography;
using Honua.Core.Features.FeatureStore.Domain;
using Xunit.Abstractions;

namespace Honua.Server.Tests.Features.Protocols.GeoServices.FeatureServer.Services;

public sealed partial class PbfQueryFormatterTests(ITestOutputHelper output)
{
    [Fact]
    public void MeasurePointPages()
    {
        const int pages = 24;
        var layer = CreatePointLayer();
        var features = Enumerable.Range(1, 1000)
            .Select(id => Feature.Create(id, CreatePointWkb(-158d + id / 1000d, 21d + id / 2000d),
                ImmutableDictionary<string, object?>.Empty.Add("objectid", (long)id)))
            .ToImmutableArray();
        var result = QueryResult<Feature>.Create(features.Length, features);
        byte[] Encode() => _sut.FormatAsPbf(result, layer, returnGeometry: true, outputSrid: null,
            returnZ: false, returnM: false, geometryPrecision: null, maxAllowableOffset: null,
            outFields: null).response;

        var reference = Encode();
        output.WriteLine($"pbf-bytes={reference.Length} sha256={Convert.ToHexString(SHA256.HashData(reference))}");
        for (var warmup = 0; warmup < 24; warmup++)
        {
            Assert.True(reference.AsSpan().SequenceEqual(Encode()));
        }
        for (var round = 0; round < 9; round++)
        {
            var before = GC.GetAllocatedBytesForCurrentThread();
            var start = Stopwatch.GetTimestamp();
            byte[] last = [];
            for (var page = 0; page < pages; page++)
            {
                last = Encode();
            }
            var elapsed = Stopwatch.GetElapsedTime(start);
            var allocated = GC.GetAllocatedBytesForCurrentThread() - before;
            Assert.True(reference.AsSpan().SequenceEqual(last));
            output.WriteLine($"pbf-round={round} ms/page={elapsed.TotalMilliseconds / pages:F3} bytes/page={allocated / pages}");
        }
    }
}
