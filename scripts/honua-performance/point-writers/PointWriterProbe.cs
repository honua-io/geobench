// Copy into Honua.Protocols.OgcApi.UnitTests in the pinned server worktree to run.
using System.Collections.Immutable;
using System.Diagnostics;
using System.Reflection;
using System.Text.Json;
using Honua.Core.Configuration;
using Honua.Core.Features.FeatureStore.Domain;
using Honua.Core.Features.Infrastructure.Abstractions;
using Honua.Core.Features.Metadata.Domain.V2;
using Honua.Core.Features.Shared.Models;
using Honua.Infrastructure.GeoJson;
using Honua.Infrastructure.Services;
using Honua.Protocols.Ogc.Api.Features;
using Honua.Protocols.Ogc.Common;
using Microsoft.Extensions.Options;
using NetTopologySuite.Geometries;
using NetTopologySuite.IO;
using NSubstitute;
using Xunit.Abstractions;

namespace Honua.Server.Tests.Features.Protocols.Ogc.Api.Features;

public sealed class PointWriterProbe(ITestOutputHelper output)
{
    [Fact]
    public void ComparePageWriters()
    {
        const int pagesPerSample = 20;
        var resource = new MetadataV2Object
        {
            SchemaFields = [
                new() { Name = "id", Type = MetadataV2FieldType.Integer, SemanticRoles = ["id.primary"] },
                new() { Name = "category", Type = MetadataV2FieldType.String },
                new() { Name = "population", Type = MetadataV2FieldType.Integer },
                new() { Name = "temperature", Type = MetadataV2FieldType.Double },
                new() { Name = "description", Type = MetadataV2FieldType.String }
            ]
        };
        var options = Options.Create(new LimitsOptions());
        var geometry = new OgcFeaturesGeometryServices(new GeometryService(options),
            Substitute.For<ICoordinateTransformService>(), options);
        var wkb = new WKBWriter(ByteOrder.LittleEndian);
        var page = Enumerable.Range(1, 100).Select(i => Feature.Create(i,
            wkb.Write(new Point(-120.12345678 + i / 1024d, 35.98765432 - i / 1024d)),
            new Dictionary<string, object?>
            {
                ["id"] = (long)i, ["category"] = "park", ["population"] = (long)i * 123,
                ["temperature"] = i * .125, ["description"] = "synthetic point " + i
            }.ToImmutableDictionary(StringComparer.OrdinalIgnoreCase))).ToImmutableArray();
        var links = ImmutableArray<Link>.Empty;

        // One call into the private production entry point per arm and page.
        const BindingFlags flags = BindingFlags.NonPublic | BindingFlags.Static;
        var type = typeof(OgcFeaturesQueryHandler);
        var contextType = type.GetNestedType("DirectFeaturePayloadContext", BindingFlags.NonPublic)!;
        var context = Activator.CreateInstance(contextType, nonPublic: true)!;
        contextType.GetProperty("Resource")!.SetValue(context, resource);
        contextType.GetProperty("GeometryServices")!.SetValue(context, geometry);
        contextType.GetProperty("AxisOrder")!.SetValue(context, AxisOrder.EastNorth);
        contextType.GetProperty("Links")!.SetValue(context, links);
        contextType.GetProperty("NormalizeFeatureIds")!.SetValue(context, true);
        var schema = contextType.GetProperty("Schema")!;
        var materialized = type.GetMethod("MaterializeDirectFallbackFeatures", flags)!;
        var direct = type.GetMethod("CreateDirectFeatureCollectionPayload", flags)!;
        object[] args = [page, context];

        ReadOnlyMemory<byte> Materialized()
        {
            schema.SetValue(context, new GeoJsonFeatureBaseBuilder.PreparedSchema(resource, false));
            var features = (GeoJsonFeature[])materialized.Invoke(null, args)!;
            var collection = OgcGeoJsonFeatureBuilder.CreateCollectionWithOwnedFeatures(features, null, links);
            return OgcFeaturesQueryHandler.CreateMaterializedFeatureCollectionPayload(collection).Bytes;
        }

        ReadOnlyMemory<byte> Direct()
        {
            schema.SetValue(context, null); // direct writer builds its own per-response schema
            return ((OgcFeaturesQueryHandler.OgcCollectionPayload)direct.Invoke(null, args)!).Bytes;
        }

        using var baseline = JsonDocument.Parse(Materialized());
        using var candidate = JsonDocument.Parse(Direct());
        foreach (var key in new[] { "type", "features", "numberReturned", "links" })
            Assert.True(JsonElement.DeepEquals(baseline.RootElement.GetProperty(key),
                candidate.RootElement.GetProperty(key)), key);
        Assert.Equal(100, candidate.RootElement.GetProperty("numberReturned").GetInt32());

        for (var i = 0; i < 150; ++i) { Materialized(); Direct(); }
        output.WriteLine($"runtime|{System.Runtime.InteropServices.RuntimeInformation.FrameworkDescription}");
        output.WriteLine("round|arm|ms_per_page|bytes_allocated_per_page");
        for (var round = 1; round <= 24; ++round)
        {
            foreach (var arm in round % 2 == 1 ? new[] { "materialized", "direct" } : new[] { "direct", "materialized" })
            {
                Func<ReadOnlyMemory<byte>> write = arm == "direct" ? Direct : Materialized;
                var start = Stopwatch.GetTimestamp();
                var allocated = GC.GetAllocatedBytesForCurrentThread();
                for (var i = 0; i < pagesPerSample; ++i) write();
                allocated = GC.GetAllocatedBytesForCurrentThread() - allocated;
                var elapsed = Stopwatch.GetElapsedTime(start).TotalMilliseconds;
                output.WriteLine(FormattableString.Invariant(
                    $"{round}|{arm}|{elapsed / pagesPerSample:F6}|{allocated / pagesPerSample}"));
            }
        }
    }
}
