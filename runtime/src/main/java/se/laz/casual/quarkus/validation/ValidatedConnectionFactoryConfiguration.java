/*
 * Copyright (c) 2026, The casual project. All rights reserved.
 *
 * This software is licensed under the MIT license, https://opensource.org/licenses/MIT
 */
package se.laz.casual.quarkus.validation;

/**
 * Contains validated managed connection factory configuration.
 *
 * @param host outbound host
 * @param port outbound port
 * @param poolName network connection pool name
 * @param poolSize network connection pool size, or {@code null} when omitted for reverse outbound
 */
public record ValidatedConnectionFactoryConfiguration(String host, int port, String poolName, Integer poolSize)
{}
