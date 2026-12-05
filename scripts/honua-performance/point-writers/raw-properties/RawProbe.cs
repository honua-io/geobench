using System.Collections.Immutable;
using System.Diagnostics;
using System.Globalization;
using System.Runtime;
using System.Runtime.InteropServices;
using System.Text.Json;
using Honua.Core.Features.FeatureStore.Domain;
using Honua.Core.Features.Metadata.Domain.V2;
using Honua.Protocols.Ogc.Api.Features;
using static Honua.Protocols.Ogc.Api.Features.OgcFeaturesQueryHandler;

internal static class RawProbe
{
    public static void Main(string[] args)
    {
        CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
        using var fixtures = JsonDocument.Parse(File.ReadAllBytes(args[0]));
        var writers = new Dictionary<string, Func<OgcCollectionPayload>>();
        foreach (var fixture in fixtures.RootElement.EnumerateObject())
        {
            var fields = fixture.Value.GetProperty("fields").EnumerateArray()
                .Select(f => new MetadataV2Field { Name = f.GetString()!, Type = MetadataV2FieldType.String });
            var resource = new MetadataV2Object
            {
                Type = MetadataV2ObjectType.FeatureDataset,
                SchemaFields = [new() { Name = "id", Type = MetadataV2FieldType.Integer, SemanticRoles = ["id.primary"] }, .. fields]
            };
            var context = new RawPayloadContext(resource, [], 100_000);
            var points = ImmutableArray.CreateBuilder<RawGeoServicesFeature>();
            var geojson = ImmutableArray.CreateBuilder<RawGeoJsonFeature>();
            foreach (var row in fixture.Value.GetProperty("rows").EnumerateArray())
            {
                var id = row.GetProperty("id").GetInt32();
                var attributes = row.GetProperty("attributes").GetString();
                var geometry = row.GetProperty("geometry").GetRawText();
                var publicId = id.ToString(CultureInfo.InvariantCulture);
                points.Add(RawGeoServicesFeature.Create(id, publicId, attributes, id, -id));
                geojson.Add(RawGeoJsonFeature.Create(id, geometry, publicId, attributes));
            }
            var pointPage = points.ToImmutable();
            var geojsonPage = geojson.ToImmutable();
            writers["point-" + fixture.Name] = () => CreateRawPointFeatureCollectionPayload(pointPage, context);
            writers["geojson-" + fixture.Name] = () => CreateRawFeatureCollectionPayload(geojsonPage, context);
        }

        foreach (var (name, write) in writers)
        {
            var payload = write();
            File.WriteAllBytes(Path.Combine(args[1], name + ".json"), payload.Bytes.Span);
            File.WriteAllText(Path.Combine(args[1], name + ".prefix"), payload.StableHashLength.ToString());
        }
        Console.WriteLine($"{RuntimeInformation.FrameworkDescription}\t{GCSettings.IsServerGC}");
        while (Console.ReadLine() is { } request)
        {
            var parts = request.Split(' ');
            var write = writers[parts[0]];
            var count = int.Parse(parts[1]);
            var before = GC.GetAllocatedBytesForCurrentThread();
            var start = Stopwatch.GetTimestamp();
            for (var i = 0; i < count; i++)
                write();
            var elapsed = Stopwatch.GetElapsedTime(start);
            var bytes = GC.GetAllocatedBytesForCurrentThread() - before;
            Console.WriteLine($"{elapsed.TotalMilliseconds / count:R}\t{(double)bytes / count:R}");
        }
    }
}
